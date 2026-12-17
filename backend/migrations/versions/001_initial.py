import sqlalchemy as sa
from alembic import op

revision = "001"
down_revision = None


def upgrade():
    def table(name, cols, owned=True, indexes=()):
        columns = [
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("created", sa.String, nullable=False),
        ]
        if owned:
            columns.append(
                sa.Column(
                    "project_id",
                    sa.String,
                    sa.ForeignKey("projects.id"),
                    index=True,
                    nullable=False,
                )
            )
        kinds = {
            "s": sa.String,
            "j": sa.JSON,
            "n": sa.Integer,
            "b": sa.Boolean,
            "f": sa.LargeBinary,
        }
        for spec in cols.split():
            key, kind = spec.split(":")
            columns.append(
                sa.Column(key, kinds[kind], nullable=False, index=key in indexes)
            )
        op.create_table(name, *columns)

    table("projects", "title:s info:j rev:n", False)
    table("llm_profiles", "settings:j has_key:b", False)
    table(
        "entries",
        "kind:s parent:s position:n title:s content:s body:s rich:j meta:j locked:b stale:b rev:n",
    )
    table("content_versions", "entry_id:s snapshot:j", indexes=["entry_id"])
    table("documents", "name:s chunks:j original:f")
    table(
        "generation_tasks",
        "request:j status:s error:s cursor:n steps:j partial:s scratch:j",
    )
    table(
        "drafts",
        "task_id:s target:s rev:n kind:s content:s meta:j status:s stale:b",
        indexes=["task_id"],
    )
    table("memory_changes", "draft_id:s target:s rev:n details:j issues:j status:s")
    table("usage_records", "task_id:s model:s tokens:j elapsed:n")


def downgrade():
    for name in "usage_records memory_changes drafts generation_tasks documents content_versions entries llm_profiles projects".split():
        op.drop_table(name)
