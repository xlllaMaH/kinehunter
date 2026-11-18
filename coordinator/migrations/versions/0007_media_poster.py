"""media_metadata: poster address

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-18 22:00:00.000000

Постер страницы видео (`twitter:image`, 11.16): агент, который нашёл видео, передаёт его адрес
вместе с остальными метаданными, чтобы любой агент, подобравший брошенную загрузку, тоже смог его
скачать. NULL: у страницы постера нет.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("media_metadata", sa.Column("poster_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("media_metadata", "poster_url")
