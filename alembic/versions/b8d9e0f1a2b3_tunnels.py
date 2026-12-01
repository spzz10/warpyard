"""tunnels: member-named public URLs for a local port (SSH gateway on the edge)

Revision ID: b8d9e0f1a2b3
Revises: a7c8d9e0f1a2
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8d9e0f1a2b3"
down_revision: Union[str, Sequence[str], None] = "a7c8d9e0f1a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tunnels",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(63), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("port", name="uq_tunnels_port"),
    )
    op.create_index("ix_tunnels_user_id", "tunnels", ["user_id"])
    op.create_index("ix_tunnels_name", "tunnels", ["name"], unique=True)


def downgrade() -> None:
    op.drop_table("tunnels")
