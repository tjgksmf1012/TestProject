"""녹음 트랙 수집 서비스.

docs/04-회의-처리-파이프라인.md §2, docs/07-법적-윤리-요구사항.md §1

프런트 `frontend/src/lib/recording/` 의 서버 쪽 짝이다.

```
[폰]  RecordingClient
        │  ① 트랙 참가        POST   /api/meetings/{id}/tracks
        │  ② 5초마다 청크     PUT    …/tracks/{tid}/chunks/{seq}
        │  ③ 끊겼다 붙으면    GET    …/tracks/{tid}/chunks     → 가진 seq 목록
        │  ④ 녹음 종료        POST   …/tracks/{tid}/complete
        ▼
[서버]  chunk_store(파일)  +  track_chunks(시각)
```

## 동의 검사를 서버에서 다시 하는 이유

클라이언트 상태 머신(`session.ts`)이 이미 막고 있다. 그래도 서버가 또 막는다.
클라이언트 검사는 **UX** 이고 서버 검사는 **법적 방어선**이기 때문이다.
브라우저는 사용자 손에 있고, 요청은 curl 로도 보낼 수 있다.
제3자 녹음은 형사처벌 대상이라 (통신비밀보호법) 이건 양보할 수 없다.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from teamflow.audio import assembly, playback
from teamflow.audio.chunk_store import ChunkStore
from teamflow.config import get_settings
from teamflow.db import models as m
from teamflow.db import vocab

logger = logging.getLogger(__name__)

#: 없으면 녹음 자체를 시작할 수 없는 동의. 값은 `db/vocab.py` 가 정합니다.
RECORDING_CONSENT = str(vocab.ConsentType.RECORDING)


class ConsentError(Exception):
    """동의가 확인되지 않아 수집을 거부한다."""


class TrackError(Exception):
    """트랙 상태가 맞지 않는다."""


# ── 트랙 상태를 사람 말로 ────────────────────────────────────
#
# ⚠️ 예전에는 이렇게 나갔습니다 (결함 78).
#
#     트랙에 참가하지 못했습니다: 이미 종료된 트랙입니다 (status=completed)
#
# 두 가지가 잘못됐습니다.
#
#   1. **`status=completed` 는 우리 내부 이름**입니다. 사람은 그걸 보고
#      앱이 고장 났다고 읽습니다 — 결함 73(본문 JSON)·76(`은(는)`)과
#      같은 부류입니다. 화면에 나가는 글자는 사람의 말이어야 합니다.
#   2. **다음 할 일이 없습니다.** 결함 48 에서 배운 것이 그것입니다 —
#      나쁜 건 어색함이 아니라, 사람이 무엇을 해야 할지 모르는 것입니다.
#
# ⚠️ **모르는 상태는 지어내지 않습니다.** 아래 표에 없는 값이 오면 그 값을
# 그대로 보여 줍니다. 그럴듯한 문장을 지어내면 사람은 없는 상황을 믿습니다
# (결함 70 의 "모르는 역할은 그대로 둔다" 와 같은 규칙).
# ⚠️ **상태 문장과 다음 할 일을 나눠 둡니다.** 무슨 일이 있었는지는 상태가
# 정하지만, 무엇을 해야 하는지는 **어디서 막혔는지**가 정합니다. 녹음 화면을
# 열다 막힌 사람과, 이미 녹음 중이던 폰이 청크를 더 보내다 막힌 경우는
# 해야 할 일이 다릅니다.
_TRACK_STATE_MESSAGE: dict[str, str] = {
    "completed": "이 회의의 녹음은 이미 끝났습니다",
    "unusable": "이 트랙은 녹음이 너무 많이 끊겨 쓸 수 없습니다",
    "aborted": "이 트랙은 강제 종료됐습니다",
}

#: **늦게 도착한 조각**을 아직 받아 줄 수 있는 트랙 상태 (결함 244).
#
# ⛔ 예전에는 `recording` 하나뿐이었습니다. 그런데 데스크톱 셸은 못 올린
#    조각을 디스크에 붙잡아 두고 화면에 이렇게 적습니다:
#
#        4개가 이 컴퓨터에 남아 있습니다 — 서버가 돌아오면 다시 올립니다.
#
#    그 「다시 올리기」 단추는 **정지한 뒤에만** 나타나고, 정지하면 트랙은
#    `completed` 가 됩니다. 즉 그 단추를 누르면 서버가 전부 404 로
#    거절했습니다 — 약속이 구조적으로 지켜질 수 없었습니다. 재현했습니다
#    (조각 1·2·3·4 가 전부 404, 화면은 아무 말도 없음).
#
# ⚠️ `aborted` 는 그대로 거절합니다. 그건 회의를 **강제로 끝낸** 것이라
#    더 받을 이유가 없습니다.
_TRACK_ACCEPTS_LATE_CHUNKS = frozenset({"recording", "completed", "unusable"})

#: 이 상태를 지나면 소리가 이미 **글로 옮겨졌습니다.** 늦게 온 조각을 받으면
#: 회의록과 오디오가 갈라집니다 — 그건 못 받는 것보다 나쁩니다.
_MEETING_AUDIO_FROZEN = frozenset(
    {"queued", "processing", "needs_review", "confirmed", "failed"}
)


def is_recording_frozen(meeting_status: str) -> bool:
    """이미 처리 중·완료돼 더 이상 새 녹음을 받을 수 없는 회의 상태인지 반환한다."""
    return meeting_status in _MEETING_AUDIO_FROZEN


def describe_track_state(status: str) -> str:
    """트랙 상태 → 사람이 읽을 한 줄. 모르는 값은 **그대로** 돌려준다."""
    known = _TRACK_STATE_MESSAGE.get(status)
    if known is not None:
        return known
    # 모르는 상태. 지어내지 않고 있는 그대로 — 그래야 다음 사람이 이 표에
    # 빠진 값이 있다는 걸 알아챈다.
    return f"이 트랙은 지금 녹음을 받을 수 없습니다 (상태: {status})"


@dataclass(frozen=True, slots=True)
class ConsentStatus:
    """회의 참여자들의 동의 현황.

    `total` 은 **프로젝트 구성원 수**다. 동의 행이 있는 사람 수가 아니다.
    아래 `consent_status` 의 설명 참조 — 이 구분이 이 클래스의 전부다.
    """

    total: int
    granted: int
    refused: int

    @property
    def pending(self) -> int:
        """아직 아무 응답도 하지 않은 사람. 거부(refused)와 다르다."""
        return self.total - self.granted - self.refused

    @property
    def all_confirmed(self) -> bool:
        # 아무도 없거나, 거부가 있거나, 아직 답 안 한 사람이 있으면 아니다.
        # 빈 집합에 대한 전칭명제는 참이지만, 여기서는 그게 곧 사고다.
        return self.total > 0 and self.granted == self.total

    def describe(self) -> str:
        if self.total == 0:
            return "이 프로젝트에 구성원이 없습니다"
        if self.refused:
            return f"{self.refused}명이 녹음에 동의하지 않았습니다"
        return f"{self.pending}명이 아직 동의하지 않았습니다"


def describe_consent(status: ConsentStatus, meeting_status: str) -> str:
    """동의 현황을 **회의 국면과 함께** 한 줄로.

    ## ⛔ 이 함수가 생긴 이유 (결함 251)

    예전에는 API 가 이렇게 지었다.

        "전원 동의했습니다. 녹음을 시작할 수 있습니다" if all_confirmed
        else status.describe()

    **회의가 어느 국면인지 안 봤다.** 렌더해서 확인했다 — 녹음이 이미 끝나고
    검토를 기다리는 회의(`needs_review`)의 로비에서 이랬다.

        동의 칸   : 전원 동의했습니다. 녹음을 시작할 수 있습니다
        참가자 칸 : 전원 종료했습니다. 회의 처리가 …

    **한 화면이 스스로 모순됐다.** 처리에 실패한 회의(`failed`)와 검토를
    끝낸 회의(`confirmed`)는 「2명이 아직 동의하지 않았습니다」였다 — 이미
    지나간 회의에 대고 동의를 재촉한 것이다.

    ⚠️ 늦은 동의 제출 자체는 **막지 않는다** (`submit_consent` 참조).
    기록으로서 의미가 있고, 보관·성문 동의는 회의가 끝난 뒤에 정하는 것이
    오히려 자연스럽다. 여기서 고치는 것은 **말**이다.
    """
    if meeting_status in _MEETING_AUDIO_FROZEN:
        # 녹음이 끝난 회의. 무엇을 하라고 재촉하지 않고 **지나간 사실**로 적는다.
        if status.total == 0:
            return "이 프로젝트에 구성원이 없습니다"
        if status.refused:
            return f"이 회의의 녹음은 끝났습니다 — {status.refused}명은 동의하지 않은 채였습니다"
        if status.pending:
            return f"이 회의의 녹음은 끝났습니다 — {status.pending}명은 응답하지 않은 채였습니다"
        return "이 회의의 녹음은 끝났습니다 — 전원 동의한 상태로 진행됐습니다"
    if status.all_confirmed:
        return "전원 동의했습니다. 녹음을 시작할 수 있습니다"
    return status.describe()


def consent_status(session: Session, meeting_id: int) -> ConsentStatus:
    """이 회의의 녹음 동의(①단계) 현황.

    ⚠️ **분모는 프로젝트 구성원이다.** 동의 행이 있는 사람이 아니다.

    예전에는 `recording_consents` 행만 셌다. 그러면 3명 팀에서 1명만 동의해도
    total=1, granted=1 이라 **"전원 동의했습니다. 녹음을 시작할 수 있습니다"**
    가 떴다. 법적 게이트가 초록불을 켜 주는데 두 사람은 아무 말도 한 적이
    없는 상태다.

    같은 오류가 두 곳에서 났었다 — 여기와 `join_track`. 뿌리가 같다:
    **응답하지 않은 사람을 분모에서 빼면 침묵이 동의가 된다.**

    ⚠️ 남는 한계 둘. 숨기지 않고 적는다.

    1. 회의에 안 오는 구성원이 있으면 그 사람이 응답할 때까지 녹음을 시작할
       수 없다. 그게 안전한 쪽이다 — 반대로 하면 "출석한 사람만 동의하면 된다"
       가 되는데, 시스템은 누가 출석했는지 모른다.
    2. 앱을 켜지 않고 자리에 앉아 있는 사람은 시스템이 알 수 없다. 소프트웨어가
       해줄 수 있는 게 없고, 화면에서 육안 확인을 요구하는 수밖에 없다.
    """
    meeting = session.get(m.Meeting, meeting_id)
    if meeting is None:
        return ConsentStatus(total=0, granted=0, refused=0)

    member_ids = set(
        session.scalars(
            select(m.Member.user_id).where(m.Member.project_id == meeting.project_id)
        ).all()
    )

    rows = session.scalars(
        select(m.RecordingConsent).where(
            m.RecordingConsent.meeting_id == meeting_id,
            m.RecordingConsent.consent_type == RECORDING_CONSENT,
        )
    ).all()

    # 구성원이 아닌 사람의 동의 행은 세지 않는다. 있어서는 안 되지만
    # (`submit_consent` 가 막는다), 있다고 해서 분자를 부풀리면 안 된다.
    granted = sum(1 for r in rows if r.consented and r.user_id in member_ids)
    refused = sum(1 for r in rows if not r.consented and r.user_id in member_ids)
    return ConsentStatus(total=len(member_ids), granted=granted, refused=refused)


def require_consent(session: Session, meeting_id: int) -> ConsentStatus:
    """회의 **전체**가 동의했는가. 이것만으로는 부족하다 — 아래를 같이 쓴다."""
    status = consent_status(session, meeting_id)
    if not status.all_confirmed:
        raise ConsentError(status.describe())
    return status


def require_own_consent(session: Session, meeting_id: int, user_id: int) -> None:
    """**이 사람 본인**이 동의했는가.

    ⚠️ 전체 동의만 확인하면 구멍이 난다. `consent_status` 는 동의 행이 있는
    사람만 세므로, **동의 행이 아예 없는 사람은 분모에도 안 들어간다.**
    다른 참석자 셋이 동의를 마쳐 놓으면 넷째 사람은 아무 기록 없이 트랙을
    만들고 자기 목소리를 올릴 수 있었다.

    그 오디오는 발화가 되고 기여도 계산에 들어간다. 개인정보보호법이
    요구하는 건 "회의가 동의를 받았다" 가 아니라 **"이 사람이 동의했다"**
    이므로, 법적 방어선이 통째로 없는 상태였다 (docs/07 L1·P1).

    회의 도중 철회하면 그 즉시 여기서 막힌다 — 청크마다 확인하기 때문이다.
    이미 받은 것은 지우지 않는다. 철회는 소급하지 않는다.
    """
    row = session.scalars(
        select(m.RecordingConsent).where(
            m.RecordingConsent.meeting_id == meeting_id,
            m.RecordingConsent.user_id == user_id,
            m.RecordingConsent.consent_type == RECORDING_CONSENT,
        )
    ).one_or_none()

    if row is None:
        raise ConsentError("본인의 녹음 동의 기록이 없습니다")
    if not row.consented:
        raise ConsentError("녹음에 동의하지 않았습니다")


def require_project_member(session: Session, meeting_id: int, user_id: int) -> None:
    """이 회의가 속한 프로젝트의 구성원인가 (docs/07 P7).

    동의는 "내 목소리를 써도 된다" 는 것이고, 이건 "이 회의에 들어올 자격이
    있는가" 다. 둘은 다른 질문이라 따로 확인한다 — 남의 프로젝트 회의에
    동의서를 내고 들어가는 걸 동의 검사만으로는 막을 수 없다.
    """
    meeting = session.get(m.Meeting, meeting_id)
    if meeting is None:
        raise TrackError("회의를 찾을 수 없습니다")

    member = session.scalars(
        select(m.Member).where(
            m.Member.project_id == meeting.project_id,
            m.Member.user_id == user_id,
        )
    ).one_or_none()
    if member is None:
        raise ConsentError("이 프로젝트의 구성원이 아닙니다")


#: 3단계 동의. ②③ 을 거부해도 서비스는 동작해야 한다 (필요 최소 수집 원칙).
#:
#: ⚠️ 목록을 여기 손으로 적지 않는다 — `db/vocab.py` 가 원본이고 CHECK
#: 제약도 거기서 나온다. 손으로 적어 두면 서비스가 받아 준 값을 데이터베이스가
#: 거절하는 (또는 그 반대의) 상태가 생기고, 그건 **법적 요구가 갈라지는**
#: 것이다 — 사람은 동의했다고 알고 있는데 기록이 없다.
CONSENT_TYPES = vocab.consent_values()


def submit_consent(
    session: Session,
    *,
    meeting_id: int,
    user_id: int,
    consent_type: str,
    consented: bool,
    ip_address: str | None = None,
) -> m.RecordingConsent:
    """동의를 제출하거나 철회한다.

    같은 (회의, 사람, 종류) 는 행 하나다. 다시 제출하면 덮어쓴다 —
    화면을 새로고침해도 동의가 두 번 세어지면 안 된다.

    ## 철회는 소급하지 않는다

    `consented=False` 로 바꾸면 **이후 청크만** 막힌다. 이미 받은 오디오는
    지우지 않는다. 그건 삭제 요청(docs/07 P6)이라는 별도 절차이고, 보존기간
    삭제 잡이 따로 처리한다. 여기서 지워 버리면 이미 승인된 업무의 근거가
    끊어진다.

    ⚠️ 회의가 이미 끝난 뒤의 동의 제출은 막지 않는다. 늦게 낸 동의도
    기록으로서 의미가 있고, 녹음은 어차피 트랙 상태로 막힌다.
    """
    if consent_type not in CONSENT_TYPES:
        raise ValueError(f"알 수 없는 동의 종류입니다: {consent_type}")

    require_project_member(session, meeting_id, user_id)

    row = session.scalars(
        select(m.RecordingConsent).where(
            m.RecordingConsent.meeting_id == meeting_id,
            m.RecordingConsent.user_id == user_id,
            m.RecordingConsent.consent_type == consent_type,
        )
    ).one_or_none()

    clean_ip = (ip_address or "").strip() or None
    if row is None:
        try:
            with session.begin_nested():
                row = m.RecordingConsent(
                    meeting_id=meeting_id,
                    user_id=user_id,
                    consent_type=consent_type,
                    consented=consented,
                    ip_address=clean_ip,
                )
                session.add(row)
                session.flush()
        except IntegrityError:
            row = session.scalars(
                select(m.RecordingConsent).where(
                    m.RecordingConsent.meeting_id == meeting_id,
                    m.RecordingConsent.user_id == user_id,
                    m.RecordingConsent.consent_type == consent_type,
                )
            ).one()
            row.consented = consented
            row.consented_at = datetime.now(UTC)
            if clean_ip:
                row.ip_address = clean_ip
            session.flush()
    else:
        row.consented = consented
        row.consented_at = datetime.now(UTC)
        if clean_ip:
            row.ip_address = clean_ip
        session.flush()

    return row


def consent_roster(session: Session, meeting_id: int) -> list[dict]:
    """**프로젝트 구성원 전원**에 대한 동의 현황.

    동의 행이 있는 사람만 보여주면 아무 의미가 없다 — 아직 아무 응답도 하지
    않은 사람이 화면에서 사라지기 때문이다. 그 사람이야말로 기다려야 하는
    대상이다.
    """
    meeting = session.get(m.Meeting, meeting_id)
    if meeting is None:
        raise TrackError("회의를 찾을 수 없습니다")

    members = session.execute(
        select(m.Member.user_id, m.User.name)
        .join(m.User, m.User.id == m.Member.user_id)
        .where(m.Member.project_id == meeting.project_id)
        .order_by(m.Member.user_id)
    ).all()

    rows = session.scalars(
        select(m.RecordingConsent).where(m.RecordingConsent.meeting_id == meeting_id)
    ).all()
    by_user: dict[int, dict[str, bool]] = {}
    for row in rows:
        by_user.setdefault(row.user_id, {})[row.consent_type] = row.consented

    roster = []
    for user_id, name in members:
        answers = by_user.get(user_id, {})
        roster.append(
            {
                "user_id": user_id,
                "name": name,
                # None = 아직 응답 없음. False(거부)와 구분해야 한다 —
                # 화면이 "기다리는 중" 과 "거부함" 을 다르게 말해야 하므로.
                "recording": answers.get("recording"),
                "raw_audio_retention": answers.get("raw_audio_retention"),
                "voiceprint_storage": answers.get("voiceprint_storage"),
            }
        )
    return roster


def join_track(
    session: Session,
    *,
    meeting_id: int,
    user_id: int,
    started_at: datetime,
    device_label: str | None = None,
    sample_rate: int | None = None,
) -> m.MeetingTrack:
    """트랙을 만들거나 기존 것을 돌려준다.

    멱등이다. 회의 도중 브라우저를 새로고침해도 같은 트랙으로 이어붙는다 —
    새 트랙이 생기면 그 사람이 두 명으로 세어진다.

    게이트가 셋이다. 하나라도 빠지면 방어선이 아니다.
        1. 이 프로젝트 구성원인가          (docs/07 P7)
        2. **본인이** 동의했는가            (docs/07 P1) ← 이게 빠져 있었다
        3. 참석자 전원이 동의했는가        (docs/07 L1)
    """
    require_project_member(session, meeting_id, user_id)
    require_own_consent(session, meeting_id, user_id)

    meeting = session.get(m.Meeting, meeting_id)
    if meeting is None or meeting.capture_mode != "single":
        require_consent(session, meeting_id)
    else:
        # 오프라인 1기기 대면 모드라도 명시적으로 녹음을 거부한 팀원이 있으면 차단한다.
        single_status = consent_status(session, meeting_id)
        if single_status.refused > 0:
            raise ConsentError(single_status.describe())
    if meeting is not None and meeting.status in _MEETING_AUDIO_FROZEN:
        raise TrackError(
            "이 회의는 이미 처리에 들어가 새로 녹음에 참여할 수 없습니다 — "
            "로비에서 회의 상태를 확인하세요."
        )
    if meeting is not None and meeting.started_at is None:
        # 달력에서 예약만 해 둔 회의를 실제로 녹음 시작하는 순간 열린 시각을 기록한다.
        meeting.started_at = started_at

    track = session.scalars(
        select(m.MeetingTrack).where(
            m.MeetingTrack.meeting_id == meeting_id,
            m.MeetingTrack.user_id == user_id,
        )
    ).one_or_none()

    if track is not None:
        if track.status != "recording":
            raise TrackError(
                f"{describe_track_state(track.status)} — 로비에서 회의 상태를 확인하세요."
            )
        return track

    try:
        with session.begin_nested():
            track = m.MeetingTrack(
                meeting_id=meeting_id,
                user_id=user_id,
                device_label=device_label,
                started_at=started_at,
                sample_rate=sample_rate,
                status="recording",
                gaps=[],
                capture_warnings=[],
            )
            session.add(track)
            session.flush()
    except IntegrityError:
        track = session.scalars(
            select(m.MeetingTrack).where(
                m.MeetingTrack.meeting_id == meeting_id,
                m.MeetingTrack.user_id == user_id,
            )
        ).one()
        if track.status != "recording":
            raise TrackError(
                f"{describe_track_state(track.status)} — 로비에서 회의 상태를 확인하세요."
            ) from None
    return track


def _load_track(session: Session, meeting_id: int, track_id: int) -> m.MeetingTrack:
    track = session.get(m.MeetingTrack, track_id)
    if track is None or track.meeting_id != meeting_id:
        raise TrackError("트랙을 찾을 수 없습니다")
    return track


def store_chunk(
    session: Session,
    store: ChunkStore,
    *,
    meeting_id: int,
    track_id: int,
    seq: int,
    client_at_ms: int,
    data: bytes,
) -> m.TrackChunk:
    """청크 하나를 저장한다. 같은 seq 를 다시 받으면 덮어쓴다 (멱등).

    **파일을 먼저 쓰고 DB 행을 넣는다.** 순서가 중요하다.
    DB 를 먼저 쓰면 파일 쓰기가 실패했을 때 "가지고 있다"고 답하게 되고,
    클라이언트는 다시 올릴 기회를 잃는다. 반대 순서면 최악의 경우 고아
    파일이 남을 뿐인데, 그건 재개 조회가 파일시스템을 보므로 스스로 복구된다.
    """
    track = _load_track(session, meeting_id, track_id)
    if track.status not in _TRACK_ACCEPTS_LATE_CHUNKS:
        raise TrackError(
            f"{describe_track_state(track.status)} — 더 이상 녹음을 보낼 수 없습니다."
        )
    # 이미 처리에 들어간 회의에는 어떤 상태의 트랙이든 새 청크를 받지 않는다.
    meeting = session.get(m.Meeting, meeting_id)
    if meeting is not None and meeting.status in _MEETING_AUDIO_FROZEN:
        raise TrackError(
            "이 회의는 이미 처리에 들어가 더 이상 녹음 조각을 받을 수 없습니다 — "
            "처리 전에 올려야 합니다."
        )

    # 매 청크마다 프로젝트 구성원 자격 및 동의를 재확인한다 (추방된 전 팀원 및 도중 철회 차단).
    require_project_member(session, meeting_id, track.user_id)
    require_own_consent(session, meeting_id, track.user_id)
    if meeting is None or meeting.capture_mode != "single":
        require_consent(session, meeting_id)
    else:
        single_status = consent_status(session, meeting_id)
        if single_status.refused > 0:
            raise ConsentError(single_status.describe())

    store.write(meeting_id, track_id, seq, data)

    chunk = session.scalars(
        select(m.TrackChunk).where(
            m.TrackChunk.track_id == track_id, m.TrackChunk.seq == seq
        )
    ).one_or_none()

    if chunk is None:
        try:
            with session.begin_nested():
                chunk = m.TrackChunk(
                    track_id=track_id, seq=seq, bytes=len(data), client_at_ms=client_at_ms
                )
                session.add(chunk)
                session.flush()
        except IntegrityError:
            chunk = session.scalars(
                select(m.TrackChunk).where(
                    m.TrackChunk.track_id == track_id, m.TrackChunk.seq == seq
                )
            ).one()
            chunk.bytes = len(data)
            chunk.client_at_ms = client_at_ms
            session.flush()
    else:
        chunk.bytes = len(data)
        chunk.client_at_ms = client_at_ms

    # 이미 끝난 트랙에 뒤늦게 올라온 조각도 보존기간·개인 삭제 대상에 반드시 잡히게 한다.
    if track.status != "recording":
        register_audio_asset(session, store, meeting_id=meeting_id, track_id=track_id)

    return chunk


def stored_seqs(store: ChunkStore, *, meeting_id: int, track_id: int) -> list[int]:
    """재개용. 서버가 실제로 **파일로** 가지고 있는 seq 목록."""
    return store.stored_seqs(meeting_id, track_id)


@dataclass(frozen=True, slots=True)
class TrackSummary:
    """클라이언트가 녹음을 마치며 보고하는 품질 정보.

    `frontend/…/client.ts` 의 `RecordingSummary` 와 짝이다.
    """

    ended_at: datetime
    coverage: float
    total_gap_ms: int
    longest_gap_ms: int
    gaps: list[dict]
    capture_confidence: float
    capture_warnings: list[dict]
    stop_reason: str | None = None
    #: `MediaRecorder.start(timeslice)` 값. 서버가 배치를 다시 계산할 때 쓴다.
    timeslice_ms: int = 5_000
    #: 소리가 **실제로** 시작된 시각 (결함 230). 옛 클라이언트는 안 보낸다.
    started_at: datetime | None = None


def _epoch_ms(value: datetime) -> int:
    """DB 에서 온 datetime 을 epoch ms 로. SQLite 는 naive 로 돌려준다."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp() * 1000)


def build_plan(session: Session, track: m.MeetingTrack, *, timeslice_ms: int) -> assembly.TrackPlan:
    """서버가 **실제로 받은** 청크로 배치 계획을 세운다.

    클라이언트 보고와 별개로 계산한다. 오디오를 실제로 배치하는 건 서버이므로
    배치의 근거도 서버가 가진 사실이어야 한다 (`audio/assembly.py` 참고).
    """
    rows = session.scalars(
        select(m.TrackChunk).where(m.TrackChunk.track_id == track.id)
    ).all()
    return assembly.plan_track(
        [assembly.ChunkRecord(seq=r.seq, client_at_ms=r.client_at_ms) for r in rows],
        timeslice_ms=timeslice_ms,
        started_at_ms=_epoch_ms(track.started_at),
        ended_at_ms=_epoch_ms(track.ended_at or track.started_at),
    )


# 이 아래면 트랙을 쓰지 않는다. frontend timeline.ts 의 MIN_USABLE_COVERAGE 와 같은 값.
MIN_USABLE_COVERAGE = 0.8


def complete_track(
    session: Session,
    store: ChunkStore,
    *,
    meeting_id: int,
    track_id: int,
    summary: TrackSummary,
) -> m.MeetingTrack:
    """녹음 종료를 기록한다.

    클라이언트가 보고한 커버리지를 **그대로 믿지 않는다.** 서버가 실제로 받은
    청크로 배치를 다시 계산해 더 나쁜 쪽을 택한다. 클라이언트는 자기가 *만든*
    청크를 기준으로 계산하는데, 그중 일부는 업로드에 실패해 서버에 없다.

    저장되는 공백 목록은 **서버 계산 + 클라이언트만 아는 것**의 합집합이다.
    `track_muted`(청크는 오는데 내용이 무음)는 서버가 알 방법이 없으므로
    클라이언트 보고를 그대로 받는다.
    """
    track = _load_track(session, meeting_id, track_id)
    meeting = session.get(m.Meeting, meeting_id)
    if meeting is not None and meeting.status in _MEETING_AUDIO_FROZEN:
        raise TrackError(
            "이 회의는 이미 처리에 들어가 트랙을 다시 마감할 수 없습니다."
        )
    if track.status == "aborted":
        raise TrackError(
            f"{describe_track_state(track.status)} — 강제 종료된 트랙은 다시 마감할 수 없습니다."
        )
    track.ended_at = summary.ended_at

    # ⛔ **트랙이 열린 시각과 소리가 시작된 시각은 다르다** (결함 230).
    #
    # `started_at` 은 녹음 화면이 **열릴 때** POST 되고, 사람은 그 뒤에
    # 마이크 권한을 허용하고 안내를 읽고 「녹음 시작」을 누른다. 커버리지는
    # `[started_at, ended_at]` 창에 대해 재므로, 그 머뭇거린 시간이 통째로
    # `recorder_stalled` 공백으로 잡혔다. 같은 12초 녹음을 재 봤다:
    #
    #     바로 시작    → 75.6%  · unusable
    #     20초 뒤 시작 → 33.5%  · unusable
    #
    # 오디오는 똑같고 **버튼을 늦게 눌렀다는 것뿐**이다. 커버리지는
    # 기여도(발화량)로 이어지므로, 안내를 꼼꼼히 읽은 사람이 불리해진다.
    #
    # ⚠️ 창만 고치지 않고 **트랙에 적어 둔다.** `build_plan` 은 재생
    #    파이프라인(`playback_positions`)도 부르는데, 거기서도 같은 창을
    #    쓰기 때문이다 — 한 곳에서만 고치면 두 벌이 된다.
    # ⚠️ 옛 클라이언트는 안 보낸다. 그때는 있던 값을 그대로 둔다.
    if summary.started_at is not None:
        track.started_at = summary.started_at

    plan = build_plan(session, track, timeslice_ms=summary.timeslice_ms)

    # 파일이 실제로 있는지도 본다. DB 행은 있는데 파일이 없으면 그건 공백이다.
    on_disk = set(store.stored_seqs(meeting_id, track_id))
    placed = {p.seq for p in plan.placements}
    orphaned = placed - on_disk

    coverage = min(float(summary.coverage), plan.coverage)
    if placed:
        coverage = min(coverage, (len(placed) - len(orphaned)) / len(placed))

    server_gaps = [
        {"reason": g.reason, "startMs": g.start_ms, "endMs": g.end_ms, "durationMs": g.duration_ms}
        for g in plan.gaps
    ]
    # 서버가 볼 수 없는 원인만 클라이언트에서 가져온다
    client_only = [g for g in summary.gaps if g.get("reason") == "track_muted"]

    track.coverage = round(coverage, 3)
    track.total_gap_ms = max(summary.total_gap_ms, plan.total_gap_ms)
    track.longest_gap_ms = max(summary.longest_gap_ms, plan.longest_gap_ms)
    track.gaps = server_gaps + client_only
    track.capture_confidence = round(float(summary.capture_confidence), 3)
    track.capture_warnings = summary.capture_warnings
    track.stop_reason = summary.stop_reason
    track.status = "completed" if coverage >= MIN_USABLE_COVERAGE else "unusable"

    register_audio_asset(session, store, meeting_id=meeting_id, track_id=track_id)

    session.flush()
    return track


def register_audio_asset(
    session: Session,
    store: ChunkStore,
    *,
    meeting_id: int,
    track_id: int,
    retention_days: int | None = None,
    encryption_key_id: str | None = None,
    now: datetime | None = None,
) -> m.AudioAsset | None:
    """녹음 원본을 **보존기간 관리 대상으로 등록한다.**

    ## 왜 이게 필요한가

    ⚠️ 이걸 부르는 코드가 저장소에 **하나도 없었습니다.**

    매일 04:00 에 도는 `purge-expired-audio` 는 이 저장소에서 유일하게
    "법적 요구사항" 이라고 명시된 잡입니다(docs/07 P5). 그런데 그 잡은
    `audio_assets` 테이블만 훑는데, **운영 코드 어디에서도 그 행이
    만들어지지 않았습니다.**

    결과: 잡은 매일 성공하고 `"오디오 0건 삭제 (0.0MB 확보)"` 를 남깁니다.
    로그를 보는 사람에게는 "지울 게 없었다" 로 읽힙니다. 실제로는
    **생체인식정보(음성)가 30일이 아니라 무기한** 남아 있었습니다.
    `raw_audio_retention_days` 설정값도 읽는 코드가 0곳이라 값을 바꿔도
    아무 효과가 없었습니다.

    `revoke_user_data`(P6, 개인 삭제 요청)도 같은 테이블을 보므로,
    삭제 요청이 들어와도 그 사람의 청크 파일은 그대로 남았습니다.

    ## 언제 부르는가

    **트랙이 끝날 때**입니다. 그때부터 보존기간 시계가 돕니다. 녹음
    중에 등록하면 아직 자라고 있는 것에 만료 시각을 붙이는 셈이고,
    회의가 길어지면 회의 도중에 만료될 수 있습니다.

    강제 종료(`force_finish_tracks`)한 트랙도 등록합니다 — 쓸 수 없는
    녹음이어도 **파일은 디스크에 있고, 그건 지워야 할 개인정보입니다.**

    Returns:
        만든(또는 이미 있던) 행. 청크가 하나도 없으면 None.
    """
    settings = get_settings()
    now = now or datetime.now(UTC)
    days = settings.raw_audio_retention_days if retention_days is None else retention_days
    key_id = (
        settings.audio_encryption_key_id
        if encryption_key_id is None
        else encryption_key_id
    )
    storage_key = store.storage_key(meeting_id, track_id)

    # 멱등하게. 종료 요청은 재시도될 수 있고, 두 번 등록하면 같은 파일에
    # 만료 시각이 둘 생겨 **먼저 온 쪽이 지운 뒤 나중 것이 실패로 남습니다.**
    existing = session.scalars(
        select(m.AudioAsset).where(
            m.AudioAsset.track_id == track_id,
            m.AudioAsset.kind == "raw",
        )
    ).one_or_none()
    if existing is not None:
        stored_bytes = store.total_bytes(meeting_id, track_id)
        if stored_bytes > 0 and existing.deleted_at is None:
            existing.bytes = stored_bytes
        return existing

    stored_bytes = store.total_bytes(meeting_id, track_id)
    if stored_bytes == 0:
        # 올라온 청크가 없다. 지울 것도 없으므로 등록하지 않는다 —
        # 등록하면 삭제 잡이 매번 "파일 없음" 을 세게 된다.
        logger.info(
            "track=%s 는 저장된 청크가 없어 보존 대상으로 등록하지 않습니다", track_id
        )
        return None

    asset = m.AudioAsset(
        meeting_id=meeting_id,
        track_id=track_id,
        storage_key=storage_key,
        encryption_key_id=key_id,
        kind="raw",
        bytes=stored_bytes,
        retention_until=now + timedelta(days=days),
    )
    session.add(asset)
    session.flush()
    logger.info(
        "track=%s 원본 %.1fMB 를 보존 대상으로 등록 — %s 이후 삭제",
        track_id,
        stored_bytes / 1_048_576,
        asset.retention_until.date().isoformat(),
    )
    return asset


def track_health(session: Session, meeting_id: int) -> list[dict]:
    """회의의 트랙별 상태. 승인 화면에서 "이 트랙은 못 씁니다"를 띄우는 근거.

    ⭐ **녹음 중인 트랙에는 `coverage` 도 `total_gap_ms` 도 없습니다.**
    둘 다 `complete_track` 에서만 채워지므로, 회의가 끝나기 전에는 NULL 입니다.
    그동안 로비는 모든 트랙을 "녹음 중" 이라고 불렀습니다 — 폰이 죽어
    조각이 한 개도 안 와도 똑같이 "녹음 중" 이었습니다 (결함 83).

    로비의 존재 이유가 **회의 중에** 망가지는 폰을 찾는 것인데, 그걸 할 수
    있는 시점이 회의가 끝난 뒤였습니다. 그때는 이미 그 회의를 못 살립니다.

    그래서 **살아 있다는 신호**를 같이 줍니다.

        chunk_count  지금까지 받은 조각 수
        silent_ms    마지막 소식 이후 흐른 시간 (조각이 없으면 시작 시각 기준)

    ⚠️ 시간을 **서버가 잽니다.** 조각의 `client_at_ms` 는 녹음하는 폰의
    동기화된 시계 기준이고, 로비를 보는 사람의 브라우저 시계는 그것과
    다를 수 있습니다. 화면에서 빼면 시계가 어긋난 만큼 전부 죽은 것으로
    보이거나 전부 멀쩡한 것으로 보입니다 — 운행도표의 축 문제와 같습니다.

    ⚠️ 판단은 여기서 하지 않습니다. 문턱값(`WARN_GAP_MS`)과 문구는 화면이
    정합니다. 여기서는 **재기만** 합니다.
    """
    tracks = session.scalars(
        select(m.MeetingTrack)
        .where(m.MeetingTrack.meeting_id == meeting_id)
        .order_by(m.MeetingTrack.id)
    ).all()

    # 트랙마다 따로 세면 N번 왕복한다. 한 번에 가져온다.
    track_ids = [t.id for t in tracks]
    signs: dict[int, tuple[int, datetime | None]] = {}
    if track_ids:
        rows = session.execute(
            select(
                m.TrackChunk.track_id,
                func.count(m.TrackChunk.id),
                func.max(m.TrackChunk.received_at),
            )
            .where(m.TrackChunk.track_id.in_(track_ids))
            .group_by(m.TrackChunk.track_id)
        ).all()
        signs = {row[0]: (row[1], row[2]) for row in rows}

    now = now_utc()

    def _silent_ms(track: m.MeetingTrack) -> int | None:
        """마지막 소식 이후 흐른 밀리초. 녹음 중이 아니면 뜻이 없어 None."""
        if track.status != "recording":
            return None
        _, last_at = signs.get(track.id, (0, None))
        # 아직 한 조각도 안 왔으면 **참가한 순간**이 마지막 소식이다.
        since = last_at or track.started_at
        if since is None:
            return None
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        return max(0, int((now - since).total_seconds() * 1000))

    return [
        {
            "track_id": t.id,
            "user_id": t.user_id,
            "status": t.status,
            "coverage": float(t.coverage) if t.coverage is not None else None,
            "total_gap_ms": t.total_gap_ms,
            "capture_confidence": (
                float(t.capture_confidence) if t.capture_confidence is not None else None
            ),
            "warnings": t.capture_warnings,
            "stop_reason": t.stop_reason,
            # ── 아래 셋은 **화면이 어디가 끊겼는지 그리기 위한** 읽기
            #    전용 값입니다 (docs/16 Stage E).
            #
            #    이게 없는 동안 화면은 "42% 가 비었다" 까지만 말할 수
            #    있었습니다. 사람이 정말 알아야 하는 것은 **언제** 끊겼나
            #    입니다 — 회의 중이면 지금 폰을 확인하면 되고, 끝난 뒤면
            #    어느 결정이 그 구간에 있었는지 되짚을 수 있습니다.
            #
            #    ⚠️ 새 계산이 아닙니다. 전부 이미 저장돼 있던 값입니다.
            "gaps": t.gaps or [],
            "started_at": t.started_at,
            "ended_at": t.ended_at,
            # ── 살아 있다는 신호 (결함 83). 위 docstring 참고.
            "chunk_count": signs.get(t.id, (0, None))[0],
            "silent_ms": _silent_ms(t),
        }
        for t in tracks
    ]


def now_utc() -> datetime:
    return datetime.now(UTC)


# ══════════════════════════════════════════════════════════════
# 녹음 종료 → 처리 시작
# ══════════════════════════════════════════════════════════════
#
# 이 연결이 없으면 녹음은 저장되기만 하고 아무 일도 일어나지 않는다.
# 회의 하나는 참여자 수만큼의 트랙으로 이루어지고, **전원이 끝내야** 처리를
# 시작할 수 있다 — 한 명이라도 녹음 중이면 그 사람 발언이 통째로 빠진다.


@dataclass(frozen=True, slots=True)
class FinalizeResult:
    """녹음 종료 판정."""

    ready: bool
    #: 이번 호출이 처리 시작을 **확정한** 경우에만 True.
    #: 동시에 두 명이 종료해도 하나만 True 가 된다.
    should_enqueue: bool
    total_tracks: int
    finished_tracks: int
    reason: str


def try_finalize_meeting(
    session: Session, meeting_id: int, *, force: bool = False
) -> FinalizeResult:
    """전원이 녹음을 끝냈으면 회의를 처리 대기로 옮긴다.

    ## "전원" 은 트랙이 아니라 **동의한 사람** 기준이다

    트랙만 세면, 첫 번째 사람이 종료하는 순간 "트랙이 하나 있고 그게 끝났다"
    가 되어 처리가 시작된다. 나머지가 아직 녹음 중인데도. (실제로 그 버그를
    테스트가 잡았다.)

    동의 기록이 참여자 명단이다 (`consent_status` 와 같은 기준). 동의했는데
    아직 참가하지 않은 사람이 있으면 기다린다.

    ## 멱등하다 — 단, 행 잠금이 있어야 한다

    마지막 두 사람이 동시에 종료해도 `should_enqueue` 는 한 번만 True 다.
    두 번 큐에 들어가면 GPU 잡이 두 번 돌고 발화가 중복 저장된다.

    ⚠️ `pending` → `queued` 전이만으로는 **자물쇠가 되지 않는다.** READ
    COMMITTED 에서 두 트랜잭션이 모두 `status='pending'` 을 읽고, 판정은
    파이썬에서 이미 끝난 뒤에 UPDATE 가 나가기 때문이다. 실측(PostgreSQL 16,
    스레드 2개 + Barrier)에서 `should_enqueue` 가 **[True, True]** 로 나왔다.

    그래서 회의 행을 `FOR UPDATE` 로 잠근다. 두 번째 트랜잭션은 첫 번째가
    커밋할 때까지 `session.get` 에서 막히고, 풀린 뒤에는 `queued` 를 본다.
    SQLite 는 `FOR UPDATE` 를 무시하지만 어차피 커넥션 하나라 경합이 없다.

    회의가 끝나면 팀원 전원이 같은 순간에 "정지"를 누른다. 인원이 늘수록
    마지막 두 명이 겹칠 확률이 오르므로, 이건 이론적 경합이 아니다.

    Args:
        force: 참가하지 않은 사람을 기다리지 않는다. `/finish` 전용 —
            브라우저를 닫은 사람 때문에 회의가 영영 안 끝나는 걸 푼다.
    """
    # with_for_update — 위 독스트링 참조. 이 한 줄이 자물쇠다.
    meeting = session.get(m.Meeting, meeting_id, with_for_update=True)
    if meeting is None:
        raise TrackError("회의를 찾을 수 없습니다")

    tracks = session.scalars(
        select(m.MeetingTrack).where(m.MeetingTrack.meeting_id == meeting_id)
    ).all()
    finished = [t for t in tracks if t.ended_at is not None]

    if not tracks:
        return FinalizeResult(False, False, 0, 0, "트랙이 없습니다")

    if len(finished) < len(tracks):
        waiting = len(tracks) - len(finished)
        return FinalizeResult(
            False, False, len(tracks), len(finished), f"{waiting}명이 아직 녹음 중입니다"
        )

    if not force and meeting.capture_mode != "single":
        expected = {
            row.user_id
            for row in session.scalars(
                select(m.RecordingConsent).where(
                    m.RecordingConsent.meeting_id == meeting_id,
                    m.RecordingConsent.consent_type == RECORDING_CONSENT,
                    m.RecordingConsent.consented.is_(True),
                )
            ).all()
        }
        joined = {t.user_id for t in tracks}
        missing = expected - joined
        if missing:
            return FinalizeResult(
                False,
                False,
                len(tracks),
                len(finished),
                f"{len(missing)}명이 아직 참가하지 않았습니다",
            )

    if meeting.status != m.MeetingStatus.PENDING:
        # 이미 누가 먼저 확정했다. 상태만 알려주고 큐에는 넣지 않는다.
        return FinalizeResult(
            True, False, len(tracks), len(finished), f"이미 처리 중입니다 ({meeting.status})"
        )

    meeting.status = "queued"
    session.flush()
    return FinalizeResult(True, True, len(tracks), len(finished), "전원 녹음 종료")


def force_finish_tracks(
    session: Session,
    meeting_id: int,
    *,
    ended_at: datetime,
    reason: str = "aborted",
    store: ChunkStore | None = None,
) -> list[int]:
    """아직 녹음 중인 트랙을 강제로 종료한다.

    브라우저를 그냥 닫은 사람이 있으면 그 트랙은 영원히 'recording' 으로 남고,
    회의는 영영 처리되지 않는다. 그 상태를 사람이 풀 수 있어야 한다.

    강제 종료한 트랙은 `status='aborted'` 로 남긴다 — **'completed' 로 두면
    안 된다.** 커버리지를 계산한 적이 없는데 정상 종료로 보이면, 그 사람의
    발언량을 측정한 것처럼 취급된다 (docs/05 §4.1.1).

    Returns:
        강제 종료된 트랙 id 목록.
    """
    live = session.scalars(
        select(m.MeetingTrack).where(
            m.MeetingTrack.meeting_id == meeting_id,
            m.MeetingTrack.ended_at.is_(None),
        )
    ).all()

    for track in live:
        track.ended_at = ended_at
        track.status = "aborted"
        track.stop_reason = reason
        # 쓸 수 없는 녹음이어도 **파일은 디스크에 있고, 그건 지워야 할
        # 개인정보다.** 등록하지 않으면 보존기간 삭제가 영영 안 닿는다.
        if store is not None:
            register_audio_asset(
                session, store, meeting_id=meeting_id, track_id=track.id, now=ended_at
            )
    session.flush()
    return [t.id for t in live]


# ══════════════════════════════════════════════════════════════
# 구간 재생 (`REVIEW-004`) — 발화를 소리로
# ══════════════════════════════════════════════════════════════
#
# 발화 시각은 정렬된 공통 축의 값이고, 서빙하는 것은 청크를 이어 붙인
# 원본이다. 두 좌표 변환(공통 축 → 트랙 축 → 소리 위 위치)의 계산은
# `audio/playback.py` 에 있다 — 여기는 DB·디스크의 사실을 모아 넘긴다.


@dataclass(frozen=True, slots=True)
class PlaybackPosition:
    """이 발화를 들으려면 어느 트랙의 소리를 몇 ms 에서 틀어야 하는가."""

    track_id: int
    position_ms: int


def tracks_with_audio(
    session: Session, store: ChunkStore, *, meeting_id: int
) -> dict[int, list[int]]:
    """소리가 **디스크에 실제로 있는** 트랙 → 있는 seq 목록.

    DB 행이 아니라 파일을 센다 — 보존기간이 지나 지워진 트랙은 행이
    남아 있어도 들을 수 없고, 그건 "없다" 고 답해야 한다.
    """
    track_ids = session.scalars(
        select(m.MeetingTrack.id).where(m.MeetingTrack.meeting_id == meeting_id)
    ).all()
    found: dict[int, list[int]] = {}
    for track_id in track_ids:
        seqs = store.stored_seqs(meeting_id, track_id)
        if seqs:
            found[track_id] = seqs
    return found


def playback_map(
    session: Session,
    store: ChunkStore,
    *,
    meeting_id: int,
    timeslice_ms: int = 5_000,
) -> dict[int, PlaybackPosition]:
    """발화 id → 소리 위의 위치. 들을 수 없는 발화는 **빠져 있다.**

    빠지는 경우 셋 — 트랙이 안 정해진 발화(시연 데이터·미매핑 화자),
    소리 파일이 없는 트랙(업로드 전·보존기간 삭제), 공백 위의 발화
    (유실 구간 — 가장 가까운 소리로 당겨 붙이면 엉뚱한 말이 나온다).

    ⚠️ `timeslice_ms` 는 파이프라인의 배치 계산과 같은 값이어야 한다
    (`pipeline/runtime.py` 기본 5초). 다르면 위치가 청크 경계만큼 어긋난다.
    """
    audible = tracks_with_audio(session, store, meeting_id=meeting_id)
    if not audible:
        return {}

    tracks = session.scalars(
        select(m.MeetingTrack).where(m.MeetingTrack.id.in_(audible))
    ).all()
    # ⚠️ 이동량의 기준(min)은 소리가 있는 트랙들 위에서 잡는다 — 정렬에
    #    참여 안 한 트랙의 기본값 0 이 섞이면 기준이 오염된다 (playback.py).
    shifts = playback.track_shifts({t.id: t.offset_ms for t in tracks})

    placements: dict[int, list[assembly.PlacedChunk]] = {}
    for track in tracks:
        plan = build_plan(session, track, timeslice_ms=timeslice_ms)
        # 서빙되는 것은 디스크의 파일뿐이다. DB 행만 있고 파일이 없는
        # 청크(orphaned)를 계산에 넣으면 위치가 그만큼 뒤로 밀린다.
        on_disk = set(audible[track.id])
        placements[track.id] = [p for p in plan.placements if p.seq in on_disk]

    positions: dict[int, PlaybackPosition] = {}
    utterances = session.scalars(
        select(m.Utterance).where(
            m.Utterance.meeting_id == meeting_id,
            m.Utterance.track_id.in_(audible),
        )
    ).all()
    for utterance in utterances:
        track_id = utterance.track_id
        assert track_id is not None  # 위 in_() 필터가 보장
        track_ms = playback.track_axis_ms(
            utterance.start_ms, shift_ms=shifts[track_id]
        )
        position = playback.concat_position_ms(placements[track_id], track_ms)
        if position is not None:
            positions[utterance.id] = PlaybackPosition(track_id, position)
    return positions


def iter_track_audio(
    store: ChunkStore, *, meeting_id: int, track_id: int
) -> Iterator[bytes]:
    """트랙의 청크 파일을 seq 순서로 흘려보낸다.

    `MediaRecorder.start(timeslice)` 의 조각은 순서대로 이어 붙이면
    그대로 하나의 webm 스트림이다 — 첫 조각이 컨테이너 머리를 들고 있다.
    """
    for seq in store.stored_seqs(meeting_id, track_id):
        yield store.read(meeting_id, track_id, seq)
