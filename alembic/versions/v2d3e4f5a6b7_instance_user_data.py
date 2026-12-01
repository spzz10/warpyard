"""instances.user_data — user-supplied cloud-config applied at create/rebuild

Revision ID: v2d3e4f5a6b7
Revises: u1c2d3e4f5a6
Create Date: 2026-09-02 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "v2d3e4f5a6b7"
down_revision: Union[str, Sequence[str], None] = "u1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("instances", sa.Column("user_data", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("instances", "user_data")
