"""static_site_versions: earlier bundles of a static site, for rollback

Revision ID: d4f5b6c7d8e9
Revises: c3e4a5b6c7d8
Create Date: 2026-11-19 05:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4f5b6c7d8e9"
down_revision: Union[str, Sequence[str], None] = "c3e4a5b6c7d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "static_site_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("static_sites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
    )
    op.create_index("ix_static_site_versions_site_id", "static_site_versions", ["site_id"])


def downgrade() -> None:
    op.drop_index("ix_static_site_versions_site_id", table_name="static_site_versions")
    op.drop_table("static_site_versions")
