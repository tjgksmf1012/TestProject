"""회의·기여실행·마감이력·오디오 조회 성능 인덱스 4종 추가.

Revision ID: c9d4e2f8a103
Revises: b7e3c91a4d52
Create Date: 2026-12-08 14:35:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c9d4e2f8a103"
down_revision: str | Sequence[str] | None = "b7e3c91a4d52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_meetings_project_created", "meetings", ["project_id", "created_at"])
    op.create_index("ix_score_runs_project_computed", "score_runs", ["project_id", "computed_at"])
    op.create_index("ix_task_deadline_changes_task", "task_deadline_changes", ["task_id"])
    op.create_index("ix_audio_assets_meeting", "audio_assets", ["meeting_id"])


def downgrade() -> None:
    op.drop_index("ix_audio_assets_meeting", table_name="audio_assets")
    op.drop_index("ix_task_deadline_changes_task", table_name="task_deadline_changes")
    op.drop_index("ix_score_runs_project_computed", table_name="score_runs")
    op.drop_index("ix_meetings_project_created", table_name="meetings")
