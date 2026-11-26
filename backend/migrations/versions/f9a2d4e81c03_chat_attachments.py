"""채팅 이미지·파일 첨부 표 추가 (요구사항 정의서 §7 CHAT-006·007).

Revision ID: f9a2d4e81c03
Revises: f3c07a92b6d1
Create Date: 2026-11-26 13:05:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f9a2d4e81c03"
down_revision: str | Sequence[str] | None = "f3c07a92b6d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pk_type = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "chat_attachments",
        sa.Column("id", pk_type, primary_key=True, autoincrement=True),
        sa.Column("project_id", pk_type, sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("channel_id", pk_type, sa.ForeignKey("channels.id"), nullable=False),
        sa.Column("message_id", pk_type, sa.ForeignKey("messages.id"), nullable=False),
        sa.Column("uploader_id", pk_type, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("filename", sa.String(150), nullable=False),
        sa.Column("mime_type", sa.String(120), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_key", sa.String(300), nullable=False),
        sa.Column("retention_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('file','image')", name="ck_chat_attachment_kind"),
        sa.CheckConstraint("size_bytes > 0", name="ck_chat_attachment_size"),
    )
    op.create_index("ix_chat_attachments_message", "chat_attachments", ["message_id"])
    op.create_index(
        "ix_chat_attachments_retention",
        "chat_attachments",
        ["retention_until", "deleted_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_chat_attachments_retention", table_name="chat_attachments")
    op.drop_index("ix_chat_attachments_message", table_name="chat_attachments")
    op.drop_table("chat_attachments")
