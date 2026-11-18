"""media: video catalog independent of jobs

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-18 23:00:00.000000

Каталог «Загрузок» (11.17): одна строка на видео, залитое в хранилище. Раньше список собирался из
`files` через загрузки и элементы задания, поэтому удаление задания убирало видео из списка, а
объекты в хранилище оставались невидимыми. Теперь запись живёт сама по себе: `job_id` и
`worker_id` только подсказки (откуда видео), при удалении задания или агента они обнуляются.
Уже залитые видео переносятся из `files`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "media",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("external_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("s3_key", sa.Text(), nullable=False),
        sa.Column("thumb_key", sa.Text(), nullable=True),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("worker_id", sa.BigInteger(), nullable=True),
        sa.Column("job_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("size >= 0", name="ck_media_size_nonnegative"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_media_sha256_is_lowercase_hex"),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name="fk_media_worker_id_workers", ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name="fk_media_job_id_jobs", ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name="pk_media"),
        sa.UniqueConstraint("external_id", name="uq_media_external_id"),
    )
    op.create_index("ix_media_uploaded_at", "media", ["uploaded_at"])
    op.create_index("ix_media_job_id", "media", ["job_id"])
    # Перенос уже залитых видео: по одному на id, предпочтительнее запись с превью и самая свежая
    op.execute(
        """
        INSERT INTO media (external_id, title, size, sha256, s3_key, thumb_key, uploaded_at,
                           worker_id, job_id)
        SELECT DISTINCT ON (i.external_id)
               i.external_id, mm.title, f.size, f.sha256, f.s3_key, f.thumb_key, f.uploaded_at,
               f.worker_id, i.job_id
        FROM files f
        JOIN downloads d ON d.id = f.download_id
        JOIN items i ON i.id = d.item_id
        LEFT JOIN media_metadata mm ON mm.item_id = i.id
        WHERE f.uploaded_at IS NOT NULL AND f.s3_key IS NOT NULL
        ORDER BY i.external_id, (f.thumb_key IS NOT NULL) DESC, f.uploaded_at DESC
        """
    )


def downgrade() -> None:
    op.drop_index("ix_media_job_id", table_name="media")
    op.drop_index("ix_media_uploaded_at", table_name="media")
    op.drop_table("media")
