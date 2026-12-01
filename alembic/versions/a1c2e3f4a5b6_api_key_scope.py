"""api_keys.scope: full (default) or read-only

Revision ID: a1c2e3f4a5b6
Revises: f2b3c4d5e6f7
Create Date: 2026-11-19 02:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1c2e3f4a5b6"
down_revision: Union[str, Sequence[str], None] = "f2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # every existing key keeps the power it has today
    op.add_column("api_keys", sa.Column("scope", sa.String(length=16), nullable=False, server_default="full"))


def downgrade() -> None:
    op.drop_column("api_keys", "scope")
