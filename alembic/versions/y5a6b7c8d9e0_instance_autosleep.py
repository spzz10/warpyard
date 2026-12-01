"""instances.autosleep_days + slept_at — scale-to-zero (sleep after N idle days, wake on visit)

Revision ID: v2d3e4f5a6b7
Revises: u1c2d3e4f5a6
Create Date: 2026-09-02 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "y5a6b7c8d9e0"
down_revision: Union[str, Sequence[str], None] = "x4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("instances", sa.Column("autosleep_days", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("instances", sa.Column("slept_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("instances", "slept_at")
    op.drop_column("instances", "autosleep_days")
