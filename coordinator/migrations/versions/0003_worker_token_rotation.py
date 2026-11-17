"""worker token rotation

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-17 12:00:00.000000

Прежний токен агента живёт короткое время после ротации (6.14): агент получает новый токен
в ответе на heartbeat, подписанном ещё прежним.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("workers", sa.Column("prev_token_hash", sa.String(length=255), nullable=True))
    op.add_column(
        "workers", sa.Column("prev_token_expires_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("workers", "prev_token_expires_at")
    op.drop_column("workers", "prev_token_hash")
