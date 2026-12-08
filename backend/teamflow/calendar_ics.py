"""프로젝트 일정을 RFC 5545 iCalendar (`.ics`) 로 내보낸다 (`NFR-006`).

## 왜 별도 표 없이 즉석 생성하는가

달력 자체가 `tasks`·`meetings`·`projects` 에서 그때그때 읽어서 만드는 뷰입니다
(`services/calendar_service.py`). `.ics` 도 같은 `CalendarItem` 목록을 그대로
직렬화하면, 업무 마감일이나 회의 시각을 고쳤을 때 내보내는 파일이 어긋나지
않습니다 (대표 실패 ② 방지).

## 기여도 불변식

내보내는 일정은 날짜·제목·담당자·음성 채널 이름 같은 일정 사실만 담습니다.
점수·순위·기여 비율은 한 줄도 들어가지 않습니다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from teamflow.clock import as_utc, local_date
from teamflow.config import get_settings
from teamflow.services.calendar_service import CalendarItem

#: 일정 종류 → `.ics` 요약 말머리. 화면(`lib/calendar/month.ts`)과 같은 어휘.
_KIND_LABEL: dict[str, str] = {
    "task_start": "시작",
    "task_due": "마감",
    "meeting_planned": "예정된 회의",
    "meeting_held": "진행한 회의",
    "project_due": "프로젝트 마감",
}

#: 회의는 시작 시각 기준 1시간 블록으로 내보낸다 (종료 시각이 없을 때의 표준 기본값).
_DEFAULT_MEETING_DURATION = timedelta(hours=1)


_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _escape_text(value: str) -> str:
    """RFC 5545 §3.3.11 TEXT 이스케이프 (제어 문자 제거 포함)."""
    clean = _CTRL_RE.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))
    return (
        clean.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def _fold_line(line: str, limit: int = 75) -> str:
    """RFC 5545 §3.1 — 75옥텟 초과 줄을 CRLF + 공백으로 접는다 (UTF-8 문자 보존)."""
    if len(line.encode("utf-8")) <= limit:
        return line
    out: list[str] = []
    current = ""
    current_bytes = 0
    max_bytes = limit
    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if current and current_bytes + ch_bytes > max_bytes:
            out.append(current)
            current = " " + ch
            current_bytes = 1 + ch_bytes
            max_bytes = limit
        else:
            current += ch
            current_bytes += ch_bytes
    if current:
        out.append(current)
    return "\r\n".join(out)


def _utc_stamp(at: datetime) -> str:
    return as_utc(at).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _uid_for(item: CalendarItem, project_id: int | None = None) -> str:
    # 일정 시각을 UID 에 넣으면 날짜를 변경했을 때 기존 일정이 갱신되지 않고 중복 생성됩니다.
    ref = item.meeting_id if item.meeting_id is not None else (item.task_id or 0)
    scope = f"p{project_id}-" if project_id is not None else ""
    return f"teamflow-{scope}{item.kind}-{ref}@teamflow.local"


def _event_lines(
    item: CalendarItem, dtstamp: str, *, project_id: int | None = None
) -> list[str]:
    prefix = _KIND_LABEL.get(item.kind, item.kind)
    summary = f"[{prefix}] {item.title}"
    details: list[str] = []
    if item.who:
        details.append(f"담당: {item.who}")
    if item.channel_name:
        details.append(f"음성 채널: {item.channel_name}")
    if item.done:
        details.append("상태: 완료")

    lines = [
        "BEGIN:VEVENT",
        f"UID:{_uid_for(item, project_id)}",
        f"DTSTAMP:{dtstamp}",
    ]
    if item.kind in ("meeting_planned", "meeting_held"):
        start = as_utc(item.at).astimezone(UTC)
        end = start + _DEFAULT_MEETING_DURATION
        lines.append(f"DTSTART:{start.strftime('%Y%m%dT%H%M%SZ')}")
        lines.append(f"DTEND:{end.strftime('%Y%m%dT%H%M%SZ')}")
    else:
        # 업무 시작일·마감일·프로젝트 마감일은 팀 달력(Asia/Seoul) 기준 종일 일정으로 내보낸다.
        day = local_date(item.at)
        next_day = day + timedelta(days=1)
        lines.append(f"DTSTART;VALUE=DATE:{day.strftime('%Y%m%d')}")
        lines.append(f"DTEND;VALUE=DATE:{next_day.strftime('%Y%m%d')}")

    lines.append(f"SUMMARY:{_escape_text(summary)}")
    if details:
        lines.append(f"DESCRIPTION:{_escape_text(' / '.join(details))}")
    # RFC 5545 §3.8.1.11: VEVENT STATUS 는 TENTATIVE/CONFIRMED/CANCELLED 만 유효
    lines.append("STATUS:CONFIRMED")
    lines.append("END:VEVENT")
    return lines


def render_ics(
    project_title: str,
    items: Sequence[CalendarItem],
    *,
    now: datetime | None = None,
    project_id: int | None = None,
) -> str:
    """`CalendarItem` 목록을 RFC 5545 `.ics` 문자열(CRLF 종료)로 직렬화한다."""
    dtstamp = _utc_stamp(now if now is not None else datetime.now(UTC))
    tz_name = get_settings().project_timezone or "Asia/Seoul"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//TeamFlow AI//Calendar//KO",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape_text(project_title)}",
        f"X-WR-TIMEZONE:{_escape_text(tz_name)}",
    ]
    for item in items:
        lines.extend(_event_lines(item, dtstamp, project_id=project_id))
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_line(line) for line in lines) + "\r\n"
