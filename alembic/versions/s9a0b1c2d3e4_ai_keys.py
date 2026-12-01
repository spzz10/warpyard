"""ai_keys — per-member virtual key for the shared AI endpoint

Revision ID: s9a0b1c2d3e4
Revises: r8f9a0b1c2d3
Create Date: 2026-07-23 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "s9a0b1c2d3e4"
down_revision: Union[str, Sequence[str], None] = "r8f9a0b1c2d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_keys",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("litellm_key", sa.String(128), nullable=False),
        sa.Column("key_alias", sa.String(64), nullable=False),
        sa.Column("alias_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id"),
        sa.UniqueConstraint("key_alias"),
    )
    op.create_index("ix_ai_keys_user_id", "ai_keys", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_ai_keys_user_id", table_name="ai_keys")
    op.drop_table("ai_keys")
