"""hash oauth access tokens at rest

Revision ID: a7c8d9e0f1a2
Revises: dd4e5f6a7b8c
Create Date: 2026-11-13

oauth_tokens.token held the bearer token itself; it now holds sha256(token) hex (64 chars,
fits the existing String(64)). Expired rows are dropped, live ones hashed in place so
connected apps keep working. Not reversible (a hash cannot be turned back).
"""

import hashlib
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7c8d9e0f1a2"
down_revision: Union[str, Sequence[str], None] = "dd4e5f6a7b8c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("DELETE FROM oauth_tokens WHERE expires_at IS NOT NULL AND expires_at < CURRENT_TIMESTAMP"))
    rows = bind.execute(sa.text("SELECT id, token FROM oauth_tokens WHERE token LIKE 'wyt%'")).all()
    for row_id, token in rows:
        bind.execute(
            sa.text("UPDATE oauth_tokens SET token = :h WHERE id = :i"),
            {"h": hashlib.sha256(token.encode()).hexdigest(), "i": row_id},
        )


def downgrade() -> None:
    pass
