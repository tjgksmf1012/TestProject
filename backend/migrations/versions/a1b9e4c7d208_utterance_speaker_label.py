"""오프라인 대면 회의 익명 화자 라벨(`speaker_label`) 컬럼 추가.

Revision ID: a1b9e4c7d208
Revises: f9a2d4e81c03
Create Date: 2026-12-01 16:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a1b9e4c7d208"
down_revision = "f9a2d4e81c03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "utterances",
        sa.Column("speaker_label", sa.String(length=40), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("utterances", "speaker_label")
