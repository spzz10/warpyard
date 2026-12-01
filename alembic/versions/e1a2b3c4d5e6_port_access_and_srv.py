"""per-port source allow-lists (cloud firewall) + Minecraft SRV record ids

Revision ID: e1a2b3c4d5e6
Revises: d0f1a2b3c4d5
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e1a2b3c4d5e6"
down_revision: Union[str, Sequence[str], None] = "d0f1a2b3c4d5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("edge_mappings", sa.Column("allow_from", sa.Text(), nullable=True))
    op.add_column("instances", sa.Column("srv_record_id", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("instances", "srv_record_id")
    op.drop_column("edge_mappings", "allow_from")
