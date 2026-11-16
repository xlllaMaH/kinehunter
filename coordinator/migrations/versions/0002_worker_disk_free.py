"""worker disk_free

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-16 12:00:00.000000

Свободное место на диске агента (из heartbeat): координатор не даёт блоки агенту, у которого
оно ниже порога (5.14).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("workers", sa.Column("disk_free", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("workers", "disk_free")
