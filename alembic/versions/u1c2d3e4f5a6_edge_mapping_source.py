"""edge_mappings.source — system (platform-managed) vs user (self-serve Ports card)

Revision ID: u1c2d3e4f5a6
Revises: t0b1c2d3e4f5
Create Date: 2026-07-24 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "u1c2d3e4f5a6"
down_revision: Union[str, Sequence[str], None] = "t0b1c2d3e4f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # every pre-existing mapping was created by the provision handler -> system
    op.add_column("edge_mappings", sa.Column("source", sa.String(6), nullable=False, server_default="system"))


def downgrade() -> None:
    op.drop_column("edge_mappings", "source")
