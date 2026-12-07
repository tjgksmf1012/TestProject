"""기여도 서비스 — 이벤트 로그에서 점수를 재계산한다.

docs/05-기여도-산정-설계.md §1

점수를 조회하는 게 아니라 **매번 다시 계산한다.**
    점수 = f(불변 이벤트 로그, 가중치 버전, 역할)

그래야 가중치를 바꿔도 과거가 오염되지 않고, 모든 숫자에 근거 이벤트가 붙는다.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from teamflow.clock import as_utc
from teamflow.contribution import sharing
from teamflow.contribution.confidence import CoverageStats
from teamflow.contribution.events import (
    Category,
    ContributionEvent,
    EventType,
    SourceKind,
)
from teamflow.contribution.profiles import (
    DEFAULT_PROFILES,
    Role,
    ScoringProfile,
    blended_profile,
)
from teamflow.contribution.scoring import MeasurementGap, TeamScoreResult, score_team
from teamflow.db import assignees, live, vocab
from teamflow.db import models as m
from teamflow.jobs import retention
from teamflow.meeting import utterance_types as ut
from teamflow.meeting.utterance_types import CLASSIFIER_MODEL
from teamflow.services import task_service


def kept_promises(session: Session, project_id: int) -> set[tuple[int, int]]:
    """지켜진 약속 — `(발화 id, 사람 id)`.

    ## 왜 이게 저장이 아니라 계산인가

    `scoring.py` 는 약속을 지켰으면 6.0, 아니면 1.5 를 줍니다. 그런데
    약속을 **지켰는지는 회의가 끝난 뒤에 정해집니다.** 회의를 처리하는
    시점에 판정해서 메타데이터에 얼려 두면, 다음 주에 그 업무를 끝내도
    점수가 1.5 에 머뭅니다 — 지킨 사람이 안 지킨 사람과 같아집니다.

    그래서 산정할 때마다 다시 봅니다. 이 파일 맨 위의 원칙 그대로입니다.

        점수 = f(불변 이벤트 로그, 가중치 버전, 역할)

    ## 무엇을 근거로 지켰다고 하는가

        약속 발화 → 그 발화를 근거로 인용한 업무 후보
                  → 승인되어 만들어진 업무 → **완료**

    이 프로젝트가 주장하는 사슬 그대로입니다. 그래서 6.0 을 받은 사람은
    **어느 말이 어느 업무가 됐는지** 화면에서 되짚을 수 있습니다.

    ⚠️ **담당자가 약속한 본인이어야 합니다.** 민수가 하겠다고 한 일을
    하늘이 끝냈으면 민수는 약속을 지킨 게 아닙니다. 이걸 안 보면
    "말만 하고 남이 하게 두는" 쪽이 가장 이득을 봅니다.

    ⚠️ 담당자가 여럿이면 **그 안에 있으면** 지킨 것입니다 (`TASK-006`).
    둘이 나눠 맡은 일을 둘이 끝냈는데 "혼자 안 했으니 약속을 안 지켰다"
    고 하면, 이 시스템은 **같이 하는 것을 벌주는** 물건이 됩니다.

    ⚠️ **업무 하나가 약속 하나를 지웁니다.** 같은 회의에서 "제가
    하겠습니다" 를 세 번 말하면 근거 발화가 셋이 될 수 있고, 그걸 다
    인정하면 4.5 가 18 이 됩니다 — **반복이 점수가 됩니다.** 가장
    이른 약속 하나만 인정합니다.
    """
    rows = session.execute(
        select(
            m.MeetingTaskCandidate.evidence_utterance_ids,
            m.Task.id,
            m.TaskAssignee.user_id,
        )
        .join(m.Task, m.Task.id == m.MeetingTaskCandidate.created_task_id)
        # ⚠️ **inner join 입니다.** 담당자가 없는 업무는 지킨 약속의 근거가
        #    될 수 없습니다 — 예전 `assignee_id IS NOT NULL` 과 같은 뜻입니다.
        #    조건은 `db/assignees.py` 에 있습니다 — 담당자를 묻는 자리가
        #    두 벌이 되면 한쪽만 고쳐집니다.
        .join(m.TaskAssignee, assignees.joined_to_tasks())
        .where(
            live.not_deleted(),
            m.Task.project_id == project_id,
            m.Task.status == task_service.DONE,
        )
    ).all()

    cited: set[int] = set()
    for evidence, _task_id, _assignee in rows:
        cited.update(evidence or ())
    if not cited:
        return set()

    # 인용된 발화 중 **약속**인 것만. 결정·질문이 근거로 붙어 있어도
    # 그건 약속을 지킨 근거가 아닙니다.
    promises = {
        row.id: (row.speaker_id, row.start_ms)
        for row in session.scalars(
            select(m.Utterance).where(
                m.Utterance.id.in_(cited),
                m.Utterance.utterance_type == ut.COMMITMENT,
            )
        )
    }

    kept: set[tuple[int, int]] = set()
    for evidence, _task_id, assignee in rows:
        mine = [
            (promises[uid][1], uid)
            for uid in (evidence or ())
            if uid in promises and promises[uid][0] == assignee
        ]
        if mine:
            kept.add((min(mine)[1], assignee))
    return kept


def load_events(session: Session, project_id: int) -> dict[int, list[ContributionEvent]]:
    rows = session.scalars(
        select(m.ContributionEventRow).where(
            m.ContributionEventRow.project_id == project_id
        )
    ).all()

    kept = kept_promises(session, project_id)

    # ⭐ **여럿이 맡은 업무의 몫**(`TASK-006`). 완료 이벤트가 몇 건인지
    # 세기만 하면 되고, 그 값이 곧 분모입니다 — 담당자 표를 보지 않습니다.
    # 왜 담당자 수가 아닌지는 `contribution/sharing.py` 에 있습니다.
    completions: dict[int, int] = {}
    for row in rows:
        if (
            row.event_type == EventType.TASK_COMPLETED.value
            and row.source_kind == SourceKind.TASK.value
        ):
            completions[row.source_id] = completions.get(row.source_id, 0) + 1

    by_user: dict[int, list[ContributionEvent]] = {}
    for row in rows:
        metadata = dict(row.event_metadata or {})

        # ⭐ 저장된 값이 있어도 **덮어씁니다.** 얼려 둔 판정은 낡은
        # 판정이고, 낡은 쪽이 이기면 위 docstring 의 이유가 무너집니다.
        if row.event_type == EventType.UTT_COMMITMENT.value:
            metadata["fulfilled"] = (row.source_id, row.user_id) in kept

        # 같은 이유로 몫도 **읽을 때** 셉니다. 완료 시점에 적어 두면
        # 담당자가 나중에 늘어도 먼저 있던 사람의 몫이 안 줄어듭니다.
        if (
            row.event_type == EventType.TASK_COMPLETED.value
            and row.source_kind == SourceKind.TASK.value
        ):
            metadata["share"] = sharing.split_share(completions.get(row.source_id, 1))

        by_user.setdefault(row.user_id, []).append(
            ContributionEvent(
                user_id=row.user_id,
                event_type=EventType(row.event_type),
                occurred_at=row.occurred_at,
                source_kind=SourceKind(row.source_kind),
                source_id=row.source_id,
                magnitude=float(row.magnitude or 0.0),
                metadata=metadata,
            )
        )
    return by_user


def load_profiles(session: Session, project_id: int) -> dict[int, ScoringProfile]:
    """멤버의 역할 비중에서 가중치 프로파일을 만든다.

    겸직(개발 70% + 기획 30%)은 혼합 프로파일이 된다.
    """
    members = session.scalars(
        select(m.Member).where(m.Member.project_id == project_id)
    ).all()

    profiles: dict[int, ScoringProfile] = {}
    for member in members:
        shares_raw = member.role_shares or {}
        shares: dict[Role, float] = {}
        for key, value in shares_raw.items():
            try:
                shares[Role(key)] = float(value)
            except (ValueError, TypeError):
                continue

        profiles[member.user_id] = _profile_from_shares(shares)

    return profiles


def load_former_profiles(session: Session, project_id: int) -> dict[int, ScoringProfile]:
    """**나간 사람**을 재던 역할 가중치 (결함 327).

    나간 사람의 기여 이벤트는 계산에 그대로 남습니다
    (`TeamScoreResult.former_members` 참고). 그러면 **그 사람을 재던 역할
    비중**도 남아 있어야 합니다 — 없으면 같은 순간에 다시 계산해도 몫이
    움직이고, 그만큼을 남은 사람들이 나눠 가집니다.

    ⚠️ **`load_profiles` 에 합치지 마십시오.** 「지금 구성원인가」를 정하는
    것이 그 표라서, 합치면 `score_team` 이 나간 사람을 못 찾고 화면이 다시
    「사용자 #3」 을 띄웁니다 (결함 222). 고치다 실제로 그렇게 됐습니다.
    """
    return {
        user_id: _profile_from_shares(shares)
        for user_id, shares in _remembered_role_shares(session, project_id).items()
    }


def _profile_from_shares(shares: dict[Role, float]) -> ScoringProfile:
    """역할 비중 → 가중치 프로파일. **한 곳에서만** 정합니다.

    ⚠️ 두 벌이 되면 나간 사람과 남은 사람이 다른 규칙으로 재집니다 —
    이 저장소의 실패 ②입니다.
    """
    if not shares or sum(shares.values()) <= 0:
        return DEFAULT_PROFILES[Role.DEVELOPER]
    if len(shares) == 1:
        return DEFAULT_PROFILES[next(iter(shares))]
    return blended_profile(shares)


def _remembered_role_shares(session: Session, project_id: int) -> dict[int, dict[Role, float]]:
    """나갈 때 **적어 둔** 역할 비중 (결함 327).

    `members` 행은 사라지지만 `_remember_departure` 가 `audit_logs` 에
    그 순간의 `role_shares` 를 적어 둡니다. 이 저장소가 「사라진 것」을
    기억하는 자리는 거기 하나입니다(결함 320 의 무른 회의와 같은 방법).

    ⛔ **지어내지 않습니다.** 적어 둔 게 없으면(이 기록이 생기기 전에
    나간 사람) 여기 안 담기고, 부르는 쪽이 기본 프로파일을 씁니다 —
    오늘까지의 동작 그대로입니다. 모르는 것을 아는 척하지 않습니다.

    같은 사람이 여러 번 나갔으면 **마지막 기록**이 답입니다.
    """
    rows = session.scalars(
        select(m.AuditLog)
        .where(
            m.AuditLog.project_id == project_id,
            m.AuditLog.action == "member_removed",
        )
        .order_by(m.AuditLog.at, m.AuditLog.id)
    ).all()

    out: dict[int, dict[Role, float]] = {}
    for row in rows:
        hit = re.match(r"^members/(\d+)$", row.target or "")
        if hit is None:
            continue
        before = row.before if isinstance(row.before, dict) else {}
        raw = before.get("role_shares")
        if not isinstance(raw, dict):
            continue
        shares: dict[Role, float] = {}
        for key, value in raw.items():
            try:
                shares[Role(key)] = float(value)
            except (ValueError, TypeError):
                continue
        if shares:
            out[int(hit[1])] = shares
    return out


def load_coverage(
    session: Session,
    project_id: int,
    *,
    member_count: int | None = None,
    track_stats: tuple[int, int] | None = None,
    utterance_classifier_stats: tuple[int, int] | None = None,
) -> CoverageStats:
    """신뢰도 계산의 입력. 데이터가 얼마나 갖춰졌는지."""
    now_utc = datetime.now(UTC)
    # 1) 회의 수 집계 (total + recorded 단일 쿼리 통합)
    m_row = session.execute(
        select(
            func.sum(
                case(
                    (
                        or_(
                            m.Meeting.started_at.is_not(None),
                            m.Meeting.scheduled_at.is_(None),
                            m.Meeting.scheduled_at <= now_utc,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            func.sum(
                case(
                    (m.Meeting.status.in_(("confirmed", "needs_review")), 1),
                    else_=0,
                )
            ),
        ).where(m.Meeting.project_id == project_id)
    ).one()
    meetings_total = int(m_row[0] or 0)
    meetings_recorded = int(m_row[1] or 0)

    meeting_ids = select(m.Meeting.id).where(m.Meeting.project_id == project_id)
    # 2) 발화 수 집계 (total + speaker_certain 단일 쿼리 통합)
    u_row = session.execute(
        select(
            func.count(m.Utterance.id),
            func.sum(
                case(
                    (
                        (m.Utterance.speaker_id.is_not(None))
                        & (m.Utterance.speaker_source.in_(vocab.certain_values())),
                        1,
                    ),
                    else_=0,
                )
            ),
        ).where(m.Utterance.meeting_id.in_(meeting_ids))
    ).one()
    utterances_total = int(u_row[0] or 0)
    utterances_certain = int(u_row[1] or 0)

    # 3) 녹음 트랙 품질 (사전 집계값이 있으면 재사용, 없으면 단일 쿼리 집계)
    if track_stats is not None:
        tracks_total, tracks_usable = track_stats
    else:
        t_row = session.execute(
            select(
                func.count(m.MeetingTrack.id),
                func.sum(case((m.MeetingTrack.status == "completed", 1), else_=0)),
            ).where(
                m.MeetingTrack.meeting_id.in_(meeting_ids),
                m.MeetingTrack.ended_at.is_not(None),
            )
        ).one()
        tracks_total = int(t_row[0] or 0)
        tracks_usable = int(t_row[1] or 0)

    # 4) 발언 유형 분류기 통계 (load_events 가 읽은 이벤트에서 사전 집계 가능)
    if utterance_classifier_stats is not None:
        utterances_scored, utterances_model = utterance_classifier_stats
    else:
        scored_events = session.execute(
            select(
                m.ContributionEventRow.event_metadata, m.ContributionEventRow.event_type
            ).where(
                m.ContributionEventRow.project_id == project_id,
                m.ContributionEventRow.source_kind == "utterance",
            )
        ).all()
        utterances_scored = 0
        utterances_model = 0
        for metadata, event_type in scored_events:
            if event_type in ("utt_social", "utt_other"):
                continue
            utterances_scored += 1
            if (metadata or {}).get("classifier") == CLASSIFIER_MODEL:
                utterances_model += 1

    project = session.get(m.Project, project_id)
    project_days = 0
    github_days = 0
    if project and project.started_at and project.github_repo:
        started_utc = as_utc(project.started_at)
        end_utc = as_utc(project.deadline) if project.deadline is not None else now_utc
        project_days = max(0, (end_utc - started_utc).days)
        if project.github_verified_at:
            verified_days = (end_utc - as_utc(project.github_verified_at)).days
            github_days = max(0, min(project_days, verified_days))

    if member_count is None:
        member_count = (
            session.scalar(
                select(func.count(m.Member.id)).where(m.Member.project_id == project_id)
            )
            or 0
        )
    peer_submitted = (
        session.scalar(
            select(func.count(m.PeerReview.id)).where(
                m.PeerReview.project_id == project_id
            )
        )
        or 0
    )
    peer_expected = member_count * max(0, member_count - 1) if peer_submitted else 0

    return CoverageStats(
        meetings_total=meetings_total,
        meetings_recorded=meetings_recorded,
        utterances_total=utterances_total,
        utterances_speaker_certain=utterances_certain,
        tracks_total=tracks_total,
        tracks_usable=tracks_usable,
        utterances_scored=utterances_scored,
        utterances_model_classified=utterances_model,
        project_days=project_days,
        github_connected_days=min(github_days, project_days) if project_days else 0,
        peer_reviews_expected=peer_expected,
        peer_reviews_submitted=peer_submitted,
    )


# 이 사람 트랙의 절반 넘게 못 쓰게 됐으면 회의 기여도를 "측정 불가"로 본다.
#
# 왜 0.5 인가: 회의 한 번 끊긴 걸로 회의 영역을 통째로 빼면 과잉 반응이다.
# 절반을 넘겨 잃으면 남은 데이터로 비교하는 게 더 위험해진다.
#
# ⚠️ 남는 한계: 5번 중 1번을 잃은 사람은 여전히 조금 불리하다. 그건
# 프로젝트 전체 신뢰도(track_quality)에 반영될 뿐 개인 보정은 하지 않는다.
# 근거 없이 보정하면 그게 또 다른 왜곡이다. (docs/05 §4.1)
MIN_MEASURABLE_TRACK_RATIO = 0.5


def _load_measurement_gaps_with_totals(
    session: Session, project_id: int
) -> tuple[dict[int, list[MeasurementGap]], tuple[int, int]]:
    meeting_ids = select(m.Meeting.id).where(m.Meeting.project_id == project_id)
    rows = session.execute(
        select(
            m.MeetingTrack.user_id,
            func.count(m.MeetingTrack.id),
            func.sum(case((m.MeetingTrack.status == "completed", 1), else_=0)),
        )
        .where(
            m.MeetingTrack.meeting_id.in_(meeting_ids),
            m.MeetingTrack.ended_at.is_not(None),
        )
        .group_by(m.MeetingTrack.user_id)
    ).all()

    gaps: dict[int, list[MeasurementGap]] = {}
    tracks_total = 0
    tracks_usable = 0
    for user_id, total, usable in rows:
        total = int(total or 0)
        usable = int(usable or 0)
        tracks_total += total
        tracks_usable += usable
        if total == 0 or usable / total >= MIN_MEASURABLE_TRACK_RATIO:
            continue
        gaps[user_id] = [
            MeasurementGap(
                category=Category.MEETING,
                reason=(
                    f"녹음 {total}건 중 {total - usable}건이 끊겼습니다. "
                    "발언량을 측정할 수 없어 회의 기여도를 계산에서 제외했습니다"
                ),
                detail={"tracks_total": total, "tracks_usable": usable},
            )
        ]

    for user_id, gap in _gaps_from_deleted_audio(session, project_id).items():
        gaps.setdefault(user_id, []).append(gap)
    return gaps, (tracks_total, tracks_usable)


def load_measurement_gaps(
    session: Session, project_id: int
) -> dict[int, list[MeasurementGap]]:
    """녹음이 끊겨 발언량을 측정할 수 없는 사람을 찾는다."""
    gaps, _ = _load_measurement_gaps_with_totals(session, project_id)
    return gaps


#: `deleted_reason` 별 문구.
#:
#: ⭐ **"녹음이 끊겼습니다" 와 같은 말을 쓰면 안 된다.** 끊긴 것은 다음 회의에
#: 화면을 켜 두면 고쳐지지만, 만료와 삭제 요청은 그렇지 않다. 같은 문구가
#: 나가면 팀이 엉뚱한 대응을 하고, 삭제를 요청한 사람은 자기 권리 행사가
#: 사고처럼 적힌 것을 보게 된다.
#:
#: ⚠️ **세 값 중 하나가 오래도록 비어 있었습니다** (결함 326). `consent_refused`
#: — ② 원본 보관을 **본인이 거부**해서 전사 직후 지운 것 — 만 문구가 없어서
#: `_DELETION_REASON_UNKNOWN` 으로 떨어졌고, 화면이 「(사유 미기록)」이라고
#: 적었습니다. **같은 응답의 바로 옆 칸**에 `"deleted_reason":
#: "consent_refused"` 가 들어 있는 채로입니다. 사유는 기록돼 있는데 없다고
#: 말한 것이고, 위 ⭐ 가 막으려던 바로 그 일 — 권리 행사가 사고처럼 적히는 것
#: — 이 났습니다. 아래 짝 가드가 이제 값마다 문구가 있는지 셉니다.
_DELETION_REASON_TEXT = {
    retention.REASON_CONSENT_REFUSED: (
        "본인이 원본 보관에 동의하지 않아 전사 직후 녹음 원본을 삭제했습니다. "
        "발언량을 측정할 수 없어 회의 기여도를 계산에서 제외했습니다"
    ),
    retention.REASON_USER_REQUEST: (
        "본인 요청으로 녹음 원본을 삭제했습니다 (개인정보 삭제 요청). "
        "발언량을 측정할 수 없어 회의 기여도를 계산에서 제외했습니다"
    ),
    retention.REASON_RETENTION_EXPIRED: (
        "보존기간이 지나 녹음 원본이 삭제됐습니다. "
        "발언량을 측정할 수 없어 회의 기여도를 계산에서 제외했습니다"
    ),
}

_DELETION_REASON_UNKNOWN = (
    "녹음 원본이 삭제됐습니다 (사유 미기록). "
    "발언량을 측정할 수 없어 회의 기여도를 계산에서 제외했습니다"
)


def _gaps_from_deleted_audio(
    session: Session, project_id: int
) -> dict[int, MeasurementGap]:
    """원본이 지워져 **다시는 잴 수 없는** 회의 기여를 찾는다.

    ## 왜 필요한가

    ⚠️ 원본을 지워도 트랙 행은 `status='completed'` 로 남습니다. 그래서
    위쪽 검사는 그걸 **정상 측정된 트랙으로 셉니다.** 아직 처리되지 않은
    회의였다면 그 사람의 발화는 0건이 되고, 결과는 측정 불가가 아니라
    **사실상 0점**입니다 — "말을 안 한 사람" 과 구분되지 않습니다.

    이건 이 시스템이 가장 하지 말아야 할 일입니다 (docs/04 §2.6,
    docs/05 §5 — 측정 불가는 0점이 아니다).

    ## 이미 처리된 회의는 건드리지 않는다

    전사 텍스트가 남아 있으면 회의 기여는 **측정된 것**입니다. 원본만
    없을 뿐입니다. 그걸 측정 불가로 만들면 정당하게 잰 값을 지우는 셈이고,
    그건 반대 방향의 오답입니다.

    그래서 **발화가 하나도 없는 트랙만** 대상입니다. 판단 기준을 "삭제
    여부" 가 아니라 "잴 수 있는 근거가 남아 있는가" 로 둡니다.

    ## 사유를 구분해서 돌려준다

    만료·삭제 요청·녹음 끊김은 사람이 할 일이 전부 다릅니다. `reason`
    문자열이 화면까지 그대로 갑니다 (`contribution/view.ts`).
    """
    deleted = session.execute(
        select(
            m.MeetingTrack.user_id,
            m.AudioAsset.track_id,
            m.AudioAsset.deleted_reason,
        )
        .join(m.MeetingTrack, m.MeetingTrack.id == m.AudioAsset.track_id)
        .join(m.Meeting, m.Meeting.id == m.MeetingTrack.meeting_id)
        .where(
            m.Meeting.project_id == project_id,
            m.AudioAsset.kind == "raw",
            m.AudioAsset.deleted_at.is_not(None),
        )
    ).all()
    if not deleted:
        return {}

    # 근거가 남아 있는 트랙(발화가 있는 트랙)은 제외한다.
    track_ids = {row.track_id for row in deleted}
    with_evidence = set(
        session.scalars(
            select(m.Utterance.track_id).where(m.Utterance.track_id.in_(track_ids))
        ).all()
    )

    #: 사람마다 사유가 섞일 수 있다(하나는 만료, 하나는 삭제 요청).
    #: 그때는 **본인 요청을 우선**한다 — 사람이 직접 한 일이 더 중요한
    #: 사실이고, 만료는 시간이 지나면 어차피 전부에게 일어난다.
    priority = {retention.REASON_USER_REQUEST: 0, retention.REASON_RETENTION_EXPIRED: 1}
    chosen: dict[int, tuple[int, str | None, int]] = {}
    for row in deleted:
        if row.track_id in with_evidence:
            continue
        rank = priority.get(row.deleted_reason or "", 2)
        current = chosen.get(row.user_id)
        count = (current[2] if current else 0) + 1
        if current is None or rank < current[0]:
            chosen[row.user_id] = (rank, row.deleted_reason, count)
        else:
            chosen[row.user_id] = (current[0], current[1], count)

    return {
        user_id: MeasurementGap(
            category=Category.MEETING,
            reason=_DELETION_REASON_TEXT.get(reason or "", _DELETION_REASON_UNKNOWN),
            detail={"tracks_deleted": count, "deleted_reason": reason or "unknown"},
        )
        for user_id, (_, reason, count) in chosen.items()
    }


def compute(session: Session, project_id: int) -> TeamScoreResult:
    """프로젝트 기여도를 재계산한다."""
    profiles = load_profiles(session, project_id)
    events = load_events(session, project_id)

    # 이미 읽은 이벤트에서 발언 분류기 통계를 바로 집계해 중복 풀스캔을 없앤다.
    utt_scored = 0
    utt_model = 0
    for ev_list in events.values():
        for ev in ev_list:
            if ev.source_kind == SourceKind.UTTERANCE and ev.event_type not in (
                EventType.UTT_SOCIAL,
                EventType.UTT_OTHER,
            ):
                utt_scored += 1
                if ev.metadata.get("classifier") == CLASSIFIER_MODEL:
                    utt_model += 1

    # 이벤트가 없는 멤버도 결과에 포함되어야 한다 (0%로 표시).
    for user_id in profiles:
        events.setdefault(user_id, [])

    gaps, track_stats = _load_measurement_gaps_with_totals(session, project_id)
    # 퇴장자가 실제로 이벤트에 남아 있을 때만 감사 로그에서 과거 역할 비중을 조회한다.
    has_former = any(uid not in profiles for uid in events)
    former_profiles = load_former_profiles(session, project_id) if has_former else {}

    return score_team(
        events,
        profiles,
        load_coverage(
            session,
            project_id,
            member_count=len(profiles),
            track_stats=track_stats,
            utterance_classifier_stats=(utt_scored, utt_model),
        ),
        unmeasurable=gaps,
        former_profiles=former_profiles,
    )


def persist_run(
    session: Session,
    project_id: int,
    result: TeamScoreResult,
    *,
    now: datetime | None = None,
) -> m.ScoreRun:
    """이번 계산을 **스냅샷으로 못 박는다.**

    ## 왜 필요한가

    기여도는 조회할 때마다 이벤트 로그에서 **다시 계산합니다**(`compute`).
    그게 맞습니다 — 가중치를 바꿔도 과거가 오염되지 않고, 모든 숫자에
    근거가 붙습니다.

    그런데 사람이 "이 값으로 확정한다" 고 말하려면 **그 순간의 값**이
    고정돼 있어야 합니다. 안 그러면 확정한 뒤에 이벤트가 하나 더 들어오는
    것만으로 확정값이 가리키던 근거가 달라집니다.

    `score_runs` · `score_results` 는 처음부터 스키마에 있었는데 **쓰는
    코드가 0곳**이었습니다. 그래서 `final_contributions` 도 영원히 빈
    테이블이었고, `docs/05` §5 가 ❌ 로 금지한 **"시스템이 확정"** 쪽으로
    실제 동작했습니다.

    ## 언제 부르는가

    **확정할 때만.** 조회할 때마다 부르면 화면을 열 때마다 행이 쌓입니다.
    """
    now = now or datetime.now(UTC)
    run = m.ScoreRun(
        project_id=project_id,
        algo_version=result.algo_version,
        computed_at=now,
    )
    session.add(run)
    session.flush()

    for member in result.members.values():
        for score in member.categories.values():
            session.add(
                m.ScoreResult(
                    run_id=run.id,
                    user_id=member.user_id,
                    category=score.category.value,
                    raw_value=score.raw,
                    # 이 카테고리가 그 사람 점수에 실제로 기여한 몫.
                    # 팀 내 점유율 × 재정규화된 가중치 (scoring.py 와 같은 식).
                    weighted=score.team_share * score.weight,
                    confidence=member.confidence.value,
                    range_low=member.range_low,
                    range_high=member.range_high,
                    evidence_ids=list(score.evidence_ids),
                )
            )
    session.flush()
    return run
