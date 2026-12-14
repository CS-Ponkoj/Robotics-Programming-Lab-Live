"""Confirmed displays of hint cards (study RQ4c).

Revision ID: 0013_hint_displays
Revises: 0012_workload_surveys

Additive only: a new append-only table, one row each time the app confirms
that a hint card was on screen. Existing hint rows are unchanged and have no
displays. Downgrade drops the table, so dump the database before downgrading
a deployment that has displays.
"""

from typing import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "0013_hint_displays"
down_revision: str | None = "0012_workload_surveys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "hint_displays"


def upgrade() -> None:
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "hint_interaction_id", sa.String(length=36),
            sa.ForeignKey("hint_interactions.id"), nullable=False,
        ),
        sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("displayed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data_schema_version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_index("ix_hint_displays_hint_interaction_id", TABLE, ["hint_interaction_id"])
    op.create_index("ix_hint_displays_user_id", TABLE, ["user_id"])


def downgrade() -> None:
    if TABLE not in sa.inspect(op.get_bind()).get_table_names():
        return
    op.drop_index("ix_hint_displays_user_id", table_name=TABLE)
    op.drop_index("ix_hint_displays_hint_interaction_id", table_name=TABLE)
    op.drop_table(TABLE)
