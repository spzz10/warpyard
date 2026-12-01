"""instances.notes + instances.tags: the owner's notes and tags on a server

Revision ID: c3e4a5b6c7d8
Revises: b2d3f4a5b6c7
Create Date: 2026-11-19 04:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c3e4a5b6c7d8"
down_revision: Union[str, Sequence[str], None] = "b2d3f4a5b6c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("instances", sa.Column("notes", sa.Text(), nullable=True))
    op.add_column("instances", sa.Column("tags", sa.JSON(), nullable=False, server_default="[]"))


def downgrade() -> None:
    op.drop_column("instances", "tags")
    op.drop_column("instances", "notes")
