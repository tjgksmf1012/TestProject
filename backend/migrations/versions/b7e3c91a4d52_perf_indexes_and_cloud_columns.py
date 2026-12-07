"""핵심 테이블 복합 인덱스 · 부분 유니크 제약 · 클라우드 운영 컬럼 추가.

Revision ID: b7e3c91a4d52
Revises: a1b9e4c7d208
Create Date: 2026-12-07 16:30:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b7e3c91a4d52"
down_revision = "a1b9e4c7d208"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "meetings",
        sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "chat_attachments",
        sa.Column("blob_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.alter_column(
            "notifications",
            "github_event_id",
            existing_type=sa.Integer(),
            type_=sa.BigInteger(),
            existing_nullable=True,
        )

    op.create_index(
        "ix_user_sessions_user_active",
        "user_sessions",
        ["user_id", "revoked_at", "expires_at"],
    )
    op.create_index(
        "ix_message_mentions_user", "message_mentions", ["user_id", "message_id"]
    )
    op.create_index("ix_members_user", "members", ["user_id"])
    op.create_index(
        "ix_tasks_project_deleted_status",
        "tasks",
        ["project_id", "deleted_at", "status"],
    )
    op.create_index("ix_tasks_project_deadline", "tasks", ["project_id", "deadline"])
    op.create_index(
        "uq_tasks_origin_candidate_live",
        "tasks",
        ["origin_candidate_id"],
        unique=True,
        sqlite_where=sa.text("origin_candidate_id IS NOT NULL AND deleted_at IS NULL"),
        postgresql_where=sa.text("origin_candidate_id IS NOT NULL AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_task_assignees_user", "task_assignees", ["user_id", "task_id"]
    )
    op.create_index(
        "ix_task_dependencies_successor", "task_dependencies", ["successor_id"]
    )
    op.create_index("ix_meetings_project_status", "meetings", ["project_id", "status"])
    op.create_index(
        "ix_meetings_project_scheduled", "meetings", ["project_id", "scheduled_at"]
    )
    op.create_index(
        "ix_meeting_tracks_meeting_status",
        "meeting_tracks",
        ["meeting_id", "status"],
    )
    op.create_index("ix_meeting_tracks_user", "meeting_tracks", ["user_id"])
    op.create_index("ix_utterances_track", "utterances", ["track_id"])
    op.create_index(
        "ix_decisions_project_status", "decisions", ["project_id", "status"]
    )
    op.create_index("ix_decisions_meeting", "decisions", ["meeting_id"])
    op.create_index(
        "ix_candidates_meeting_status",
        "meeting_task_candidates",
        ["meeting_id", "review_status"],
    )
    op.create_index(
        "ix_candidates_created_task",
        "meeting_task_candidates",
        ["created_task_id"],
    )
    op.create_index(
        "ix_notifications_unread",
        "notifications",
        ["user_id", "project_id", "read_at"],
    )
    op.create_index(
        "ix_meeting_events_meeting_type",
        "meeting_events",
        ["meeting_id", "event_type"],
    )
    op.create_index("ix_audio_assets_track", "audio_assets", ["track_id"])
    op.create_index(
        "ix_audit_project_action", "audit_logs", ["project_id", "action", "at"]
    )
    op.create_index(
        "ix_reports_project_type_time",
        "reports",
        ["project_id", "report_type", "generated_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_reports_project_type_time", table_name="reports")
    op.drop_index("ix_audit_project_action", table_name="audit_logs")
    op.drop_index("ix_audio_assets_track", table_name="audio_assets")
    op.drop_index("ix_meeting_events_meeting_type", table_name="meeting_events")
    op.drop_index("ix_notifications_unread", table_name="notifications")
    op.drop_index("ix_candidates_created_task", table_name="meeting_task_candidates")
    op.drop_index("ix_candidates_meeting_status", table_name="meeting_task_candidates")
    op.drop_index("ix_decisions_meeting", table_name="decisions")
    op.drop_index("ix_decisions_project_status", table_name="decisions")
    op.drop_index("ix_utterances_track", table_name="utterances")
    op.drop_index("ix_meeting_tracks_user", table_name="meeting_tracks")
    op.drop_index("ix_meeting_tracks_meeting_status", table_name="meeting_tracks")
    op.drop_index("ix_meetings_project_scheduled", table_name="meetings")
    op.drop_index("ix_meetings_project_status", table_name="meetings")
    op.drop_index("ix_task_dependencies_successor", table_name="task_dependencies")
    op.drop_index("ix_task_assignees_user", table_name="task_assignees")
    op.drop_index("uq_tasks_origin_candidate_live", table_name="tasks")
    op.drop_index("ix_tasks_project_deadline", table_name="tasks")
    op.drop_index("ix_tasks_project_deleted_status", table_name="tasks")
    op.drop_index("ix_members_user", table_name="members")
    op.drop_index("ix_message_mentions_user", table_name="message_mentions")
    op.drop_index("ix_user_sessions_user_active", table_name="user_sessions")

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.alter_column(
            "notifications",
            "github_event_id",
            existing_type=sa.BigInteger(),
            type_=sa.Integer(),
            existing_nullable=True,
        )

    op.drop_column("chat_attachments", "blob_deleted_at")
    op.drop_column("meetings", "processing_started_at")
