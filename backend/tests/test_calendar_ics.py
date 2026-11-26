"""RFC 5545 iCalendar (`.ics`) 내보내기 및 음성 채널 ↔ 회의 연동 검증."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from teamflow import calendar_ics
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.services.calendar_service import CalendarItem

from .conftest import login_as
from .test_api import client, engine, seeded  # noqa: F401 (픽스처)

NOW = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)


def test_render_ics_uses_crlf_escapes_text_and_respects_team_calendar():
    """업무 마감은 팀 달력(Asia/Seoul) 종일 일정으로, 회의는 UTC 시각 블록으로 직렬화된다."""
    items = [
        CalendarItem(
            kind="task_due",
            # UTC 2026-09-04 16:00 == KST 2026-09-05 01:00 → 종일 일정은 20260905 여야 함
            at=datetime(2026, 9, 4, 16, 0, tzinfo=UTC),
            title="API 설계, 검토; 최종\\정리",
            task_id=7,
            who="김민수",
            done=False,
        ),
        CalendarItem(
            kind="meeting_planned",
            at=datetime(2026, 9, 6, 1, 0, tzinfo=UTC),
            title="주간 정기회의 " + "아주긴회의제목" * 10,
            meeting_id=12,
            channel_name="주간회의실",
            done=False,
        ),
    ]
    ics = calendar_ics.render_ics("TeamFlow, 졸업작품", items, now=NOW)
    assert "\r\n" in ics
    # 모든 줄은 CRLF 로 끝나며 75옥텟 접기를 따른다.
    raw_lines = ics.split("\r\n")
    assert raw_lines[0] == "BEGIN:VCALENDAR"
    assert raw_lines[-2] == "END:VCALENDAR"
    assert raw_lines[-1] == ""
    for line in raw_lines[:-1]:
        assert len(line.encode("utf-8")) <= 75

    # 접힌 줄을 펼쳐 내용 검증
    unfolded = ics.replace("\r\n ", "")
    assert "X-WR-CALNAME:TeamFlow\\, 졸업작품" in unfolded
    assert "DTSTART;VALUE=DATE:20260905" in unfolded
    assert "DTEND;VALUE=DATE:20260906" in unfolded
    assert "SUMMARY:[마감] API 설계\\, 검토\\; 최종\\\\정리" in unfolded
    assert "DTSTART:20260906T010000Z" in unfolded
    assert "DTEND:20260906T020000Z" in unfolded
    assert "음성 채널: 주간회의실" in unfolded


def test_voice_channel_links_to_meetings_and_appears_in_calendar_and_ics(
    client: TestClient, seeded  # noqa: F811
):
    """CHANNEL-002 + NFR-006: 음성 채널과 연결된 회의가 달력 API 와 `.ics` 에 함께 나온다."""
    project_id = seeded["project_id"]

    # 1. 음성 채널 생성
    ch_res = client.post(
        f"/api/projects/{project_id}/channels",
        json={"name": "개발음성방", "kind": "voice"},
    )
    assert ch_res.status_code == 201, ch_res.text
    channel_id = ch_res.json()["id"]

    # 2. 음성 채널에서 바로 회의 열기 (POST /meetings + channel_id)
    opened = client.post(
        f"/api/projects/{project_id}/meetings",
        json={"title": "즉석 개발회의", "channel_id": channel_id},
    )
    assert opened.status_code == 201, opened.text
    opened_id = opened.json()["meeting_id"]
    with db_session.session_scope() as session:
        row = session.scalar(select(m.Meeting).where(m.Meeting.id == opened_id))
        assert row is not None and row.channel_id == channel_id

    # 3. 다른 프로젝트나 없는 채널은 400 거절
    bad = client.post(
        f"/api/projects/{project_id}/meetings",
        json={"title": "잘못된 방", "channel_id": 999999},
    )
    assert bad.status_code == 400

    # 4. 일정 화면에서 음성 채널 지정해 회의 예약
    sched_at = NOW + timedelta(days=5)
    scheduled = client.post(
        f"/api/projects/{project_id}/scheduled-meetings",
        json={
            "title": "스프린트 리뷰",
            "at": sched_at.isoformat(),
            "channel_id": channel_id,
        },
    )
    assert scheduled.status_code == 201, scheduled.text
    assert scheduled.json()["channel_id"] == channel_id

    # 5. 달력 JSON 에 channel_name 이 내려온다
    cal = client.get(
        f"/api/projects/{project_id}/calendar",
        params={
            "since": (NOW - timedelta(days=2)).isoformat(),
            "until": (NOW + timedelta(days=10)).isoformat(),
        },
    )
    assert cal.status_code == 200
    planned = next(i for i in cal.json() if i["title"] == "스프린트 리뷰")
    assert planned["channel_name"] == "개발음성방"

    # 6. `.ics` 내보내기가 표준 헤더와 내용을 내려준다
    ics_res = client.get(
        f"/api/projects/{project_id}/calendar.ics",
        params={
            "since": (NOW - timedelta(days=2)).isoformat(),
            "until": (NOW + timedelta(days=10)).isoformat(),
        },
    )
    assert ics_res.status_code == 200
    assert "text/calendar" in ics_res.headers["content-type"]
    assert ics_res.headers["x-content-type-options"] == "nosniff"
    assert "private, no-store" in ics_res.headers["cache-control"]
    unfolded = ics_res.text.replace("\r\n ", "")
    assert "BEGIN:VCALENDAR" in unfolded
    assert "스프린트 리뷰" in unfolded
    assert "음성 채널: 개발음성방" in unfolded
    assert "END:VCALENDAR" in unfolded

    # 7. 역전된 기간은 400 거절
    bad_range = client.get(
        f"/api/projects/{project_id}/calendar.ics",
        params={"since": (NOW + timedelta(days=5)).isoformat(), "until": NOW.isoformat()},
    )
    assert bad_range.status_code == 400


def test_ics_export_blocks_outsiders(client: TestClient, seeded):  # noqa: F811
    with db_session.session_scope() as session:
        outsider = m.User(name="외부인", email="ics-outsider@example.com")
        session.add(outsider)
        session.flush()
        outsider_id = outsider.id
    login_as(client, outsider_id)

    res = client.get(f"/api/projects/{seeded['project_id']}/calendar.ics")
    assert res.status_code == 403
