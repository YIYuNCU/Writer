import sqlalchemy as sa
from alembic import op

revision = "002"
down_revision = "001"


def upgrade():
    op.create_table(
        "scheduler_settings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("concurrency", sa.Integer, nullable=False),
    )
    for name, fields in {
        "task_steps": {
            "position": sa.Integer,
            "dependencies": sa.JSON,
            "status": sa.String,
            "token": sa.String,
            "attempts": sa.Integer,
            "partial": sa.Text,
            "result": sa.JSON,
            "error": sa.Text,
        },
        "character_runs": {
            "origin": sa.String,
            "people": sa.JSON,
            "groups": sa.JSON,
            "version": sa.Integer,
            "phase": sa.String,
        },
    }.items():
        op.create_table(
            name,
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("created", sa.String, nullable=False),
            sa.Column(
                "project_id",
                sa.String,
                sa.ForeignKey("projects.id"),
                nullable=False,
                index=True,
            ),
            sa.Column(
                "task_id",
                sa.String,
                sa.ForeignKey("generation_tasks.id"),
                nullable=False,
                index=True,
            ),
            *(sa.Column(k, v, nullable=False) for k, v in fields.items()),
            sa.UniqueConstraint(
                "task_id", *(["position"] if name == "task_steps" else [])
            ),
        )
    op.add_column(
        "usage_records",
        sa.Column("error", sa.String, server_default="", nullable=False),
    )
    op.add_column(
        "usage_records",
        sa.Column("position", sa.Integer, server_default="-1", nullable=False),
    )


def downgrade():
    op.drop_column("usage_records", "position")
    op.drop_column("usage_records", "error")
    for name in ("character_runs", "task_steps", "scheduler_settings"):
        op.drop_table(name)
