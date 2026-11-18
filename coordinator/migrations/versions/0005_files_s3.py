"""files: S3 key and upload time

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-18 18:00:00.000000

Этап 11 (страница «Загрузки»): агент заливает готовое видео в S3-хранилище и сообщает об этом
координатору. `s3_key` это ключ видео в бакете, `uploaded_at` когда агент подтвердил заливку.
Пока оба NULL, файл лежит только на томе агента и в «Загрузках» недоступен.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("files", sa.Column("s3_key", sa.Text(), nullable=True))
    op.add_column("files", sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True))
    # Список «Загрузок» берёт только залитые файлы, новые сверху
    op.create_index(
        "ix_files_uploaded_at",
        "files",
        ["uploaded_at"],
        postgresql_where=sa.text("uploaded_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_files_uploaded_at", table_name="files")
    op.drop_column("files", "uploaded_at")
    op.drop_column("files", "s3_key")
