"""instances.auto_snapshots — per-server opt-out of automatic safety snapshots

Revision ID: v2d3e4f5a6b7
Revises: u1c2d3e4f5a6
Create Date: 2026-09-02 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "x4f5a6b7c8d9"
down_revision: Union[str, Sequence[str], None] = "w3e4f5a6b7c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("instances", sa.Column("auto_snapshots", sa.Boolean(), nullable=False, server_default="1"))


def downgrade() -> None:
    op.drop_column("instances", "auto_snapshots")
