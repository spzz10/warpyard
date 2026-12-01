"""stats add-on: what a server reports about itself (memory, disks)

Revision ID: f2b3c4d5e6f7
Revises: e1a2b3c4d5e6
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f2b3c4d5e6f7"
down_revision: Union[str, Sequence[str], None] = "e1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("instances", sa.Column("guest_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("instances", sa.Column("guest_report", sa.JSON(), nullable=True))
    op.add_column("instances", sa.Column("guest_disk_alerted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "guest_samples",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("instance_id", sa.Integer(), nullable=False),
        sa.Column("sampled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("mem_used", sa.BigInteger(), nullable=False),
        sa.Column("mem_total", sa.BigInteger(), nullable=False),
        sa.Column("disk_used", sa.BigInteger(), nullable=True),
        sa.Column("disk_total", sa.BigInteger(), nullable=True),
        sa.Column("load1", sa.Float(), nullable=True),
    )
    op.create_index("ix_guest_samples_sampled_at", "guest_samples", ["sampled_at"])
    op.create_index("ix_guest_samples_instance_at", "guest_samples", ["instance_id", "sampled_at"])


def downgrade() -> None:
    op.drop_index("ix_guest_samples_instance_at", table_name="guest_samples")
    op.drop_index("ix_guest_samples_sampled_at", table_name="guest_samples")
    op.drop_table("guest_samples")
    op.drop_column("instances", "guest_disk_alerted_at")
    op.drop_column("instances", "guest_report")
    op.drop_column("instances", "guest_seen_at")
