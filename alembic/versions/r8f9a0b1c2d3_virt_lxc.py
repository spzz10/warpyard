"""images.virt/ostemplate + instances.virt — LXC container support

Revision ID: r8f9a0b1c2d3
Revises: q7e8f9a0b1c2
Create Date: 2026-07-16 14:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "r8f9a0b1c2d3"
down_revision: Union[str, Sequence[str], None] = "q7e8f9a0b1c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("images", sa.Column("virt", sa.String(8), nullable=False, server_default="qemu"))
    op.add_column("images", sa.Column("ostemplate", sa.String(255), nullable=False, server_default=""))
    op.add_column("instances", sa.Column("virt", sa.String(8), nullable=False, server_default="qemu"))


def downgrade() -> None:
    op.drop_column("instances", "virt")
    op.drop_column("images", "ostemplate")
    op.drop_column("images", "virt")
