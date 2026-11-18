"""files: thumbnail key

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-18 21:00:00.000000

Превью видео (11.14): агент снимает кадр и заливает его в хранилище рядом с видео; `thumb_key`
это ключ этого объекта. NULL: превью нет (нет ffmpeg на агенте, файл не mp4 или кадр не снялся).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("files", sa.Column("thumb_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("files", "thumb_key")
