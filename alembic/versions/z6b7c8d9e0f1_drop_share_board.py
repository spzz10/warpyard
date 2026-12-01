"""drop the share board: board_comments table + instances.shared/shared_note + users.share_by_default

Revision ID: z6b7c8d9e0f1
Revises: y5a6b7c8d9e0
Create Date: 2026-09-23 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "z6b7c8d9e0f1"
down_revision: Union[str, Sequence[str], None] = "y5a6b7c8d9e0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index("ix_board_comments_instance_id", table_name="board_comments")
    op.drop_table("board_comments")
    op.drop_column("instances", "shared_note")
    op.drop_column("instances", "shared")
    op.drop_column("users", "share_by_default")


def downgrade() -> None:
    op.add_column("users", sa.Column("share_by_default", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("instances", sa.Column("shared", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("instances", sa.Column("shared_note", sa.String(length=140), nullable=True))
    op.create_table(
        "board_comments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("instance_id", sa.Integer(), sa.ForeignKey("instances.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("body", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_board_comments_instance_id", "board_comments", ["instance_id"])
