"""usage accounting: usage_samples.cpu, instance_usage running totals, instances.cpu_alerted_at

Revision ID: bb2c3d4e5f6a
Revises: aa1b2c3d4e5f
Create Date: 2026-09-24 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "bb2c3d4e5f6a"
down_revision: Union[str, Sequence[str], None] = "aa1b2c3d4e5f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("usage_samples", sa.Column("cpu", sa.Float(), nullable=True))
    op.add_column("instances", sa.Column("cpu_alerted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "instance_usage",
        sa.Column("instance_id", sa.Integer(), sa.ForeignKey("instances.id"), primary_key=True),
        sa.Column("last_netin", sa.Float(), nullable=True),
        sa.Column("last_netout", sa.Float(), nullable=True),
        sa.Column("last_sampled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("month", sa.String(length=7), nullable=False),
        sa.Column("month_in_bytes", sa.Float(), nullable=False, server_default="0"),
        sa.Column("month_out_bytes", sa.Float(), nullable=False, server_default="0"),
        sa.Column("alerted_80_month", sa.String(length=7), nullable=True),
        sa.Column("alerted_100_month", sa.String(length=7), nullable=True),
        sa.Column("throttled_month", sa.String(length=7), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("instance_usage")
    op.drop_column("instances", "cpu_alerted_at")
    op.drop_column("usage_samples", "cpu")
