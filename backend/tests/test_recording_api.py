"""녹음 트랙 수집 테스트.

frontend/src/lib/recording/ 이 기대하는 서버 계약을 고정한다.

가장 중요한 두 가지:
  - **동의 없이는 1바이트도 받지 않는다** (통신비밀보호법)
  - **클라이언트가 보고한 커버리지를 그대로 믿지 않는다**
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from teamflow.audio.chunk_store import ChunkStore, missing_seqs
from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session

from .conftest import login_as

NOW = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)
TIMESLICE = 5_000
CHUNK = b"\x1a\x45\xdf\xa3" + b"opus-payload" * 100  # 대충 1.2KB


# ══════════════════════════════════════════════════════════════
# chunk_store 단위 테스트 (DB 없이)
# ══════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _isolate_plaintext_chunk_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """운영 `.env` 의 AUDIO_ENCRYPTION_SECRET 이 평문 바이트 단위 테스트에 스며들지 않도록 격리."""
    from teamflow.audio import chunk_store as cs

    plain_settings = Settings(
        _env_file=None,
        environment="test",
        audio_encryption_secret="",
    )
    monkeypatch.setattr(cs, "get_settings", lambda: plain_settings)


@pytest.fixture
def store(tmp_path: Path) -> ChunkStore:
    return ChunkStore(root=tmp_path / "audio")


def test_write_and_read_roundtrip(store: ChunkStore):
    store.write(1, 2, 0, CHUNK)
    assert store.read(1, 2, 0) == CHUNK


def test_write_leaves_no_partial_file(store: ChunkStore):
    """반쪽 파일이 남으면 나중에 이어 붙일 때 그 자리에서 오디오가 깨진다."""
    store.write(1, 2, 0, CHUNK)
    leftovers = list(store.track_dir(1, 2).glob("*.part*"))
    assert leftovers == []


def test_same_seq_overwrites(store: ChunkStore):
    """업로드 큐가 재시도하면 같은 청크가 두 번 온다. PUT 은 멱등이어야 한다."""
    store.write(1, 2, 0, b"first-attempt")
    store.write(1, 2, 0, b"retry-attempt")
    assert store.read(1, 2, 0) == b"retry-attempt"
    assert store.stored_seqs(1, 2) == [0]


def test_empty_chunk_is_rejected(store: ChunkStore):
    with pytest.raises(ValueError, match="빈 청크"):
        store.write(1, 2, 0, b"")


def test_oversized_chunk_is_rejected(store: ChunkStore):
    """상한이 없으면 디스크가 찰 때까지 아무나 밀어넣을 수 있다."""
    with pytest.raises(ValueError, match="너무 큽니다"):
        store.write(1, 2, 0, b"x" * (3 * 1024 * 1024))


def test_negative_seq_is_rejected(store: ChunkStore):
    with pytest.raises(ValueError, match="0 이상"):
        store.write(1, 2, -1, CHUNK)


def test_stored_seqs_is_sorted_numerically(store: ChunkStore):
    for seq in (10, 2, 0, 101):
        store.write(1, 2, seq, CHUNK)
    # 문자열 정렬이면 [0, 10, 101, 2] 가 된다 — 0채움을 쓰는 이유다
    assert store.stored_seqs(1, 2) == [0, 2, 10, 101]


def test_stored_seqs_ignores_junk(store: ChunkStore):
    store.write(1, 2, 0, CHUNK)
    (store.track_dir(1, 2) / "notes.chunk").write_text("사람이 넣어둔 파일")
    assert store.stored_seqs(1, 2) == [0]


def test_stored_seqs_of_unknown_track_is_empty(store: ChunkStore):
    assert store.stored_seqs(999, 999) == []


def test_tracks_do_not_collide(store: ChunkStore):
    store.write(1, 10, 0, b"track-ten")
    store.write(1, 11, 0, b"track-eleven")
    assert store.read(1, 10, 0) == b"track-ten"
    assert store.read(1, 11, 0) == b"track-eleven"


def test_concatenate_follows_seq_order(store: ChunkStore, tmp_path: Path):
    for seq, payload in enumerate([b"AAA", b"BBB", b"CCC"]):
        store.write(1, 2, seq, payload)
    target = tmp_path / "out" / "track.webm"
    assert store.concatenate(1, 2, target) == 3
    assert target.read_bytes() == b"AAABBBCCC"


def test_concatenate_silently_shrinks_when_a_chunk_is_missing(
    store: ChunkStore, tmp_path: Path
):
    """⭐ 이어 붙이기만 하면 빠진 자리가 그냥 사라진다.

    무음 패딩은 타임라인 정보가 있어야 가능하다 (docs/04 §2.6).
    이 테스트는 그 사실을 코드에 못 박아 둔 것이다.
    """
    store.write(1, 2, 0, b"AAA")
    store.write(1, 2, 2, b"CCC")  # seq 1 이 없다
    target = tmp_path / "track.webm"
    store.concatenate(1, 2, target)

    assert target.read_bytes() == b"AAACCC", "빈 자리가 메워지지 않는다"
    assert missing_seqs(store.stored_seqs(1, 2), 3) == [1]


def test_missing_seqs():
    assert missing_seqs([0, 1, 2], 3) == []
    assert missing_seqs([0, 2], 3) == [1]
    assert missing_seqs([], 2) == [0, 1]
    assert missing_seqs([0, 1, 2], 2) == []


def test_total_bytes(store: ChunkStore):
    store.write(1, 2, 0, b"x" * 100)
    store.write(1, 2, 1, b"x" * 250)
    assert store.total_bytes(1, 2) == 350


# ══════════════════════════════════════════════════════════════
# API 통합 테스트
# ══════════════════════════════════════════════════════════════


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    m.Base.metadata.create_all(eng)
    db_session.configure(eng)
    yield eng
    m.Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def audio_root(tmp_path: Path) -> Path:
    return tmp_path / "audio"


@pytest.fixture
def client(engine, audio_root: Path) -> Iterator[TestClient]:
    from teamflow.api.main import app

    def _settings() -> Settings:
        return Settings(
            environment="test",
            github_webhook_secret="test-secret",
            database_url="sqlite://",
            audio_storage_root=audio_root,
        )

    app.dependency_overrides[get_settings] = _settings
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def meeting(engine) -> dict[str, int]:
    """회의 하나 + 팀원 셋. 동의는 아직 없다."""
    with db_session.session_scope() as s:
        users = [
            m.User(name="김민수", email="minsu@example.com"),
            m.User(name="이하늘", email="haneul@example.com"),
            m.User(name="박지원", email="jiwon@example.com"),
        ]
        s.add_all(users)
        s.flush()

        project = m.Project(title="TeamFlow", started_at=NOW)
        s.add(project)
        s.flush()

        # 프로젝트 구성원으로 등록한다. 예전 픽스처는 이걸 빠뜨렸고, 그래서
        # "동의만 있으면 남의 회의에도 들어갈 수 있다" 는 구멍이 보이지 않았다.
        for user in users:
            s.add(
                m.Member(
                    project_id=project.id, user_id=user.id, role_shares={"developer": 1.0}
                )
            )

        meeting = m.Meeting(
            project_id=project.id, started_at=NOW, started_by=users[0].id
        )
        s.add(meeting)
        s.flush()
        return {"meeting_id": meeting.id, "user_ids": [u.id for u in users]}


def grant_consent(user_ids: list[int], meeting_id: int, *, consented: bool = True):
    with db_session.session_scope() as s:
        for user_id in user_ids:
            s.add(
                m.RecordingConsent(
                    meeting_id=meeting_id,
                    user_id=user_id,
                    consented=consented,
                    consent_type="recording",
                )
            )


def join(client: TestClient, meeting_id: int, user_id: int):
    # 이제 서버가 "누가 요청했는가" 를 세션에서 읽는다. 트랙 주인을 요청
    # 본문으로 정할 수 없으므로, 그 사람으로 로그인한 뒤 참가한다.
    login_as(client, user_id)
    return client.post(
        f"/api/meetings/{meeting_id}/tracks",
        json={"started_at": NOW.isoformat(), "device_label": "iPhone"},
    )


def chunk_time(seq: int) -> int:
    """seq 번째 청크가 도착하는 시각. 5초마다 하나씩 온다."""
    return NOW_MS + TIMESLICE * (seq + 1)


def put_chunk(
    client: TestClient,
    meeting_id: int,
    track_id: int,
    seq: int,
    *,
    at_ms: int | None = None,
    data: bytes = CHUNK,
):
    return client.put(
        f"/api/meetings/{meeting_id}/tracks/{track_id}/chunks/{seq}",
        content=data,
        headers={"X-Client-At-Ms": str(at_ms if at_ms is not None else chunk_time(seq))},
    )


@pytest.fixture
def track(client: TestClient, meeting: dict) -> dict[str, int]:
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    response = join(client, meeting["meeting_id"], meeting["user_ids"][0])
    assert response.status_code == 201
    return {"meeting_id": meeting["meeting_id"], "track_id": response.json()["track_id"]}


# ── 동의 게이트 ────────────────────────────────────────────────


def test_join_without_consent_is_forbidden(client: TestClient, meeting: dict):
    """⭐ 동의 기록이 아예 없으면 거부한다.

    "전원 동의"를 공집합에 적용하면 참이 되지만, 여기서는 그게 곧 사고다.
    """
    response = join(client, meeting["meeting_id"], meeting["user_ids"][0])
    assert response.status_code == 403
    assert "동의" in response.json()["detail"]


def test_join_with_partial_consent_is_forbidden(client: TestClient, meeting: dict):
    """한 명이라도 응답하지 않았으면 시작할 수 없다."""
    grant_consent(meeting["user_ids"][:2], meeting["meeting_id"])
    grant_consent(meeting["user_ids"][2:], meeting["meeting_id"], consented=False)

    response = join(client, meeting["meeting_id"], meeting["user_ids"][0])
    assert response.status_code == 403
    assert "1명이 녹음에 동의하지 않았습니다" in response.json()["detail"]


def test_join_with_full_consent_succeeds(client: TestClient, meeting: dict):
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    response = join(client, meeting["meeting_id"], meeting["user_ids"][0])

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "recording"
    assert body["stored_seqs"] == []


def test_join_is_idempotent(client: TestClient, meeting: dict):
    """새로고침해도 트랙이 하나여야 한다. 둘이 되면 그 사람이 두 명으로 세어진다."""
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    first = join(client, meeting["meeting_id"], meeting["user_ids"][0]).json()
    second = join(client, meeting["meeting_id"], meeting["user_ids"][0]).json()
    assert first["track_id"] == second["track_id"]


def test_unknown_meeting_is_404(client: TestClient, meeting: dict):
    response = join(client, 99_999, meeting["user_ids"][0])
    assert response.status_code == 404


# ── 청크 업로드 ────────────────────────────────────────────────


def test_put_chunk_stores_file_and_row(
    client: TestClient, track: dict, audio_root: Path, engine
):
    response = put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert response.status_code == 200
    assert response.json() == {"seq": 0, "bytes": len(CHUNK)}

    store = ChunkStore(root=audio_root)
    assert store.read(track["meeting_id"], track["track_id"], 0) == CHUNK

    with Session(engine) as s:
        rows = s.scalars(
            select(m.TrackChunk).where(m.TrackChunk.track_id == track["track_id"])
        ).all()
        assert len(rows) == 1
        assert rows[0].client_at_ms == chunk_time(0)


def test_put_same_seq_twice_is_idempotent(client: TestClient, track: dict, engine):
    put_chunk(client, track["meeting_id"], track["track_id"], 0, data=b"first")
    put_chunk(
        client,
        track["meeting_id"],
        track["track_id"],
        0,
        at_ms=chunk_time(0) + 40,  # 재시도 시점의 시각이 조금 다르다
        data=b"retry",
    )

    with Session(engine) as s:
        rows = s.scalars(
            select(m.TrackChunk).where(m.TrackChunk.track_id == track["track_id"])
        ).all()
        assert len(rows) == 1, "재시도가 행을 두 개 만들면 안 된다"
        assert rows[0].bytes == len(b"retry")
        assert rows[0].client_at_ms == chunk_time(0) + 40


def test_put_chunk_requires_client_timestamp(client: TestClient, track: dict):
    """⭐ 시각이 없으면 공백을 절대 시각으로 복원할 수 없다."""
    response = client.put(
        f"/api/meetings/{track['meeting_id']}/tracks/{track['track_id']}/chunks/0",
        content=CHUNK,
    )
    assert response.status_code == 400
    assert "X-Client-At-Ms" in response.json()["detail"]


def test_put_empty_chunk_is_rejected(client: TestClient, track: dict):
    response = put_chunk(client, track["meeting_id"], track["track_id"], 0, data=b"")
    assert response.status_code == 400


def test_put_oversized_chunk_is_rejected(client: TestClient, track: dict):
    response = put_chunk(
        client, track["meeting_id"], track["track_id"], 0, data=b"x" * (3 * 1024 * 1024)
    )
    assert response.status_code == 400


def test_put_chunk_to_unknown_track_is_404(client: TestClient, track: dict):
    response = put_chunk(client, track["meeting_id"], 99_999, 0)
    assert response.status_code == 404


def test_put_chunk_to_another_meetings_track_is_404(client: TestClient, track: dict):
    """트랙 id 만 알면 남의 회의에 밀어넣을 수 있으면 안 된다."""
    response = put_chunk(client, track["meeting_id"] + 1, track["track_id"], 0)
    assert response.status_code == 404


def test_put_chunk_after_consent_revoked_is_forbidden(
    client: TestClient, track: dict, meeting: dict, audio_root: Path
):
    """⭐ 회의 도중 철회하면 그 즉시 수집이 멈춘다.

    클라이언트 상태 머신도 막지만, 요청은 curl 로도 보낼 수 있다.
    제3자 녹음은 형사처벌 대상이라 서버가 최종 방어선이어야 한다.
    """
    assert put_chunk(client, track["meeting_id"], track["track_id"], 0).status_code == 200

    with db_session.session_scope() as s:
        consent = s.scalars(
            select(m.RecordingConsent).where(
                m.RecordingConsent.user_id == meeting["user_ids"][1]
            )
        ).one()
        consent.consented = False

    response = put_chunk(client, track["meeting_id"], track["track_id"], 1)
    assert response.status_code == 403

    store = ChunkStore(root=audio_root)
    assert store.stored_seqs(track["meeting_id"], track["track_id"]) == [0], (
        "철회 전에 받은 것은 남는다 — 철회는 소급이 아니다 (docs/07)"
    )


# ── 재개 ──────────────────────────────────────────────────────


def test_list_chunks_reports_what_server_has(client: TestClient, track: dict):
    for seq in (0, 1, 2, 4):  # seq 3 은 업로드 실패
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    body = client.get(
        f"/api/meetings/{track['meeting_id']}/tracks/{track['track_id']}/chunks"
    ).json()

    assert body["seqs"] == [0, 1, 2, 4]
    assert body["total_bytes"] == len(CHUNK) * 4


def test_list_chunks_of_fresh_track_is_empty(client: TestClient, track: dict):
    body = client.get(
        f"/api/meetings/{track['meeting_id']}/tracks/{track['track_id']}/chunks"
    ).json()
    assert body["seqs"] == []


def test_rejoin_returns_stored_seqs_for_resume(
    client: TestClient, track: dict, meeting: dict
):
    """⭐ 재연결 시 이어서 올릴 수 있어야 한다.

    이게 없으면 매번 처음부터 다시 올려 영영 못 따라잡는다
    (frontend UploadQueue.resumeWith).
    """
    for seq in range(3):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    rejoined = join(client, meeting["meeting_id"], meeting["user_ids"][0]).json()
    assert rejoined["track_id"] == track["track_id"]
    assert rejoined["stored_seqs"] == [0, 1, 2]


# ── 종료 ──────────────────────────────────────────────────────


def complete(client: TestClient, track: dict, *, slices: int = 1, **overrides):
    """녹음 종료. `slices` 는 클라이언트가 만든 청크 수 = 녹음 길이/5초.

    종료 시각이 청크 수와 맞아야 서버가 배치를 제대로 계산한다.
    """
    payload = {
        "ended_at": (NOW + timedelta(seconds=5 * slices)).isoformat(),
        "coverage": 1.0,
        "total_gap_ms": 0,
        "longest_gap_ms": 0,
        "gaps": [],
        "capture_confidence": 1.0,
        "capture_warnings": [],
        "stop_reason": "user",
        "timeslice_ms": TIMESLICE,
    }
    payload.update(overrides)
    return client.post(
        f"/api/meetings/{track['meeting_id']}/tracks/{track['track_id']}/complete",
        json=payload,
    )


def test_complete_marks_track_completed(client: TestClient, track: dict, engine):
    for seq in range(4):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    body = complete(client, track, slices=4).json()
    assert body["status"] == "completed"
    assert body["usable"] is True
    assert body["coverage"] == 1.0

    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        assert row.ended_at is not None
        assert row.stop_reason == "user"


def test_complete_stores_gaps_and_warnings(client: TestClient, track: dict, engine):
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    complete(
        client,
        track,
        slices=1,
        coverage=0.9,
        total_gap_ms=6_000,
        longest_gap_ms=6_000,
        gaps=[{"reason": "track_muted", "durationMs": 6000}],
        capture_confidence=0.7,
        capture_warnings=[{"setting": "autoGainControl", "severity": "critical"}],
    )

    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        assert row.gaps[0]["reason"] == "track_muted"
        assert row.capture_warnings[0]["setting"] == "autoGainControl"
        assert float(row.capture_confidence) == 0.7


# ── 결함 230: 트랙이 열린 시각 ≠ 소리가 시작된 시각 ──────────────


def test_late_start_does_not_eat_coverage(client: TestClient, track: dict, engine):
    """⛔ **「녹음 시작」을 늦게 눌렀다고 커버리지가 깎이면 안 된다.**

    트랙은 녹음 화면이 **열릴 때** 만들어진다. 사람은 그 뒤에 마이크 권한을
    허용하고 안내를 읽고 버튼을 누른다. 커버리지를 `[started_at, ended_at]`
    창에 대해 재면 그 머뭇거린 시간이 통째로 공백이 된다.

    실제로 브라우저에서 잰 값 (같은 12초 녹음, 기다린 시간만 다름):

        바로 시작    → 75.6%  · unusable
        20초 뒤 시작 → 33.5%  · unusable

    오디오는 똑같다. 커버리지는 기여도(발화량)로 이어지므로, **안내를
    꼼꼼히 읽은 사람이 불리해진다.**
    """
    started = NOW + timedelta(seconds=20)  # 20초 머뭇거린 뒤 시작
    started_ms = int(started.timestamp() * 1000)
    for seq in range(4):
        put_chunk(
            client,
            track["meeting_id"],
            track["track_id"],
            seq,
            at_ms=started_ms + (seq + 1) * TIMESLICE,
        )

    body = complete(
        client,
        track,
        started_at=started.isoformat(),
        ended_at=(started + timedelta(seconds=20)).isoformat(),
    ).json()

    assert body["coverage"] == 1.0, "머뭇거린 20초가 공백으로 잡혔습니다"
    assert body["status"] == "completed"
    assert body["usable"] is True


def test_late_start_still_catches_lost_uploads(client: TestClient, track: dict):
    """⭐ 창을 고쳐도 **업로드 실패는 그대로 잡는다** — 그게 이 계산의 이유다.

    230 을 고치면서 여기가 눈을 감으면, 구멍난 트랙이 100%로 기록된다.
    """
    started = NOW + timedelta(seconds=20)
    started_ms = int(started.timestamp() * 1000)
    for seq in (0, 1, 3):  # 2 는 끝내 실패
        put_chunk(
            client,
            track["meeting_id"],
            track["track_id"],
            seq,
            at_ms=started_ms + (seq + 1) * TIMESLICE,
        )

    body = complete(
        client,
        track,
        started_at=started.isoformat(),
        ended_at=(started + timedelta(seconds=20)).isoformat(),
    ).json()

    assert body["coverage"] == 0.75, "20초 중 5초가 비었다 (유실 1개)"
    assert body["usable"] is False


def test_old_client_without_started_at_still_works(client: TestClient, track: dict, engine):
    """⚠️ 옛 클라이언트는 `started_at` 을 안 보낸다. 그때는 있던 값을 쓴다."""
    for seq in range(4):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    body = complete(client, track, slices=4).json()

    assert body["coverage"] == 1.0
    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        assert row.started_at is not None, "안 보냈다고 지우면 안 된다"


def test_started_at_is_written_to_the_track(client: TestClient, track: dict, engine):
    """⭐ 창만 고치지 않고 **트랙에 적는다.**

    `build_plan` 은 재생 파이프라인(`playback_positions`)도 부른다. 한
    곳에서만 고치면 재생 위치가 그만큼 밀린 채로 남는다.
    """
    started = NOW + timedelta(seconds=20)
    started_ms = int(started.timestamp() * 1000)
    for seq in range(4):
        put_chunk(
            client,
            track["meeting_id"],
            track["track_id"],
            seq,
            at_ms=started_ms + (seq + 1) * TIMESLICE,
        )
    complete(
        client,
        track,
        started_at=started.isoformat(),
        ended_at=(started + timedelta(seconds=20)).isoformat(),
    )

    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        stored = row.started_at
        if stored.tzinfo is None:
            stored = stored.replace(tzinfo=UTC)
        assert stored == started, "소리가 시작된 시각이 트랙에 안 남았습니다"


def test_low_coverage_track_is_marked_unusable(client: TestClient, track: dict):
    """⭐ 조용히 낮은 점수를 주는 대신 못 쓴다고 말한다.

    폰이 잠긴 사람을 "말을 안 한 사람"으로 처리하면 그건 그냥 오답이다.
    """
    for seq in range(4):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    body = complete(client, track, slices=4, coverage=0.4, total_gap_ms=36_000).json()
    assert body["status"] == "unusable"
    assert body["usable"] is False
    assert "발화량을 판단할 수 없습니다" in body["message"]


def test_server_does_not_trust_inflated_client_coverage(client: TestClient, track: dict):
    """⭐ 클라이언트는 자기가 만든 청크 기준으로 계산한다.

    그중 일부는 업로드에 실패해 서버에 없을 수 있다. 서버가 실제로 받은
    것과 대조하지 않으면 구멍난 트랙이 100%로 기록된다.
    """
    for seq in (0, 1, 3, 4, 6, 8, 9):  # 2, 5, 7 은 끝내 실패
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    body = complete(client, track, slices=10, coverage=1.0).json()

    assert body["coverage"] == 0.7, "50초 중 15초가 비었다 (유실 3개 × 5초)"
    assert body["usable"] is False


def test_server_finds_a_gap_the_client_never_reported(
    client: TestClient, track: dict, engine
):
    """⭐ 클라이언트가 "문제 없었다"고 해도 서버가 타임스탬프로 직접 본다.

    청크는 전부 도착했지만 seq 1 과 2 사이에 30초가 비어 있다.
    폰이 잠겨 레코더가 멈춘 것이고, 클라이언트 보고가 틀렸거나 없어도
    서버 혼자 알아낸다.
    """
    put_chunk(client, track["meeting_id"], track["track_id"], 0, at_ms=NOW_MS + 5_000)
    put_chunk(client, track["meeting_id"], track["track_id"], 1, at_ms=NOW_MS + 10_000)
    put_chunk(client, track["meeting_id"], track["track_id"], 2, at_ms=NOW_MS + 45_000)
    put_chunk(client, track["meeting_id"], track["track_id"], 3, at_ms=NOW_MS + 50_000)

    body = complete(client, track, slices=10, coverage=1.0, total_gap_ms=0).json()

    assert body["coverage"] == 0.4, "50초 중 30초가 비었다"
    assert body["usable"] is False

    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        assert [g["reason"] for g in row.gaps] == ["recorder_stalled"]
        assert row.gaps[0]["durationMs"] == 30_000
        assert row.total_gap_ms == 30_000


def test_server_labels_upload_loss_differently_from_a_stall(
    client: TestClient, track: dict, engine
):
    """원인이 다르면 사용자에게 할 말도 다르다.

    한쪽은 "녹음 중에는 화면을 켜두세요", 다른 쪽은 "네트워크가 불안정했습니다".
    seq 가 0부터 빽빽하게 올라간다는 성질 덕에 서버 혼자 구별한다.
    """
    for seq in (0, 1, 3, 4):  # seq 2 가 업로드에 실패했다
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    complete(client, track, slices=5, coverage=1.0)

    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        assert [g["reason"] for g in row.gaps] == ["chunk_lost"]


def test_client_only_gap_reasons_survive(client: TestClient, track: dict, engine):
    """`track_muted` 는 서버가 알 방법이 없다 — 청크는 정상적으로 오니까.

    서버 계산으로 덮어쓰면 이 정보가 사라진다.
    """
    for seq in range(4):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    complete(
        client,
        track,
        slices=4,
        coverage=0.75,
        total_gap_ms=5_000,
        gaps=[{"reason": "track_muted", "startMs": 5_000, "endMs": 10_000}],
    )

    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        reasons = [g["reason"] for g in row.gaps]
        assert "track_muted" in reasons
        assert row.coverage is not None and float(row.coverage) == 0.75


def test_server_keeps_client_coverage_when_it_is_worse(client: TestClient, track: dict):
    """반대로 클라이언트가 더 비관적이면 그쪽을 존중한다.

    청크는 다 올라왔어도 그 안이 무음일 수 있다 (mute 구간).
    서버는 그걸 알 방법이 없다.
    """
    for seq in range(10):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)

    body = complete(client, track, slices=10, coverage=0.5, total_gap_ms=30_000).json()
    assert body["coverage"] == 0.5


def test_complete_on_unknown_track_is_404(client: TestClient, track: dict):
    response = client.post(
        f"/api/meetings/{track['meeting_id']}/tracks/99999/complete",
        json={"ended_at": NOW.isoformat(), "coverage": 1.0, "total_gap_ms": 0},
    )
    assert response.status_code == 404


def test_late_chunks_are_taken_after_completion(client: TestClient, track: dict):
    """⭐ **끝난 트랙에도 늦은 조각은 받는다** (결함 244).

    데스크톱 셸은 못 올린 조각을 디스크에 붙잡아 두고 화면에 이렇게 적는다:

        4개가 이 컴퓨터에 남아 있습니다 — 서버가 돌아오면 다시 올립니다.

    그 「다시 올리기」 단추는 **정지한 뒤에만** 나타나고, 정지하면 트랙은
    `completed` 다. 예전 규칙(`recording` 만 허용)에서는 그 단추를 누르면
    서버가 전부 404 로 거절했다 — 약속이 구조적으로 지켜질 수 없었다.
    실제로 데스크톱 셸에서 재현했다(조각 1·2·3·4 가 전부 404).

    ⚠️ 그리고 **다시 계산된다.** 서버는 자기가 가진 조각으로 커버리지를
    다시 재므로, 늦게 올린 뒤 다시 `complete` 하면 판정이 고쳐진다.
    """
    for seq in (0, 1, 2, 3, 5, 6, 7, 8, 9):  # 4번만 못 올린 상태
        put_chunk(client, track["meeting_id"], track["track_id"], seq)
    first = complete(client, track, slices=10, coverage=0.9).json()
    assert first["coverage"] < 1.0

    late = put_chunk(client, track["meeting_id"], track["track_id"], 4)
    assert late.status_code == 200, late.json()

    again = complete(client, track, slices=10, coverage=1.0).json()
    assert again["coverage"] == 1.0


def test_late_chunks_are_refused_once_the_meeting_is_processed(
    client: TestClient, track: dict, engine
):
    """⛔ 처리에 들어간 뒤에는 거절한다 (결함 244의 반대편).

    그때는 소리가 **이미 글로 옮겨졌다.** 늦게 온 조각을 받으면 회의록과
    오디오가 갈라진다 — 그건 못 받는 것보다 나쁘다.
    """
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    complete(client, track)

    with Session(engine) as s:
        meeting = s.get(m.Meeting, track["meeting_id"])
        meeting.status = "processing"
        s.commit()

    response = put_chunk(client, track["meeting_id"], track["track_id"], 1)
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "처리에 들어가" in detail
    # ⚠️ 내부 상태 이름을 사람에게 보여주지 않는다 (결함 78).
    assert "status=" not in detail
    assert "processing" not in detail


def test_chunks_are_refused_after_the_track_is_aborted(
    client: TestClient, track: dict, engine
):
    """강제 종료한 트랙은 그대로 거절한다 — 더 받을 이유가 없다."""
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    with Session(engine) as s:
        row = s.get(m.MeetingTrack, track["track_id"])
        row.status = "aborted"
        s.commit()

    response = put_chunk(client, track["meeting_id"], track["track_id"], 1)
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "강제 종료" in detail
    assert "더 이상 녹음을 보낼 수 없습니다" in detail
    assert "status=" not in detail
    assert "aborted" not in detail


def test_rejoining_a_completed_track_conflicts(
    client: TestClient, track: dict, meeting: dict
):
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    complete(client, track)

    response = join(client, meeting["meeting_id"], meeting["user_ids"][0])
    assert response.status_code == 409

    # ⚠️ 사람이 읽는 문장이어야 한다 (결함 78). 예전에는 이렇게 나갔다:
    #     "이미 종료된 트랙입니다 (status=completed)"
    # 내부 상태 이름은 사람에게 아무 뜻이 없고, **다음 할 일**도 없었다.
    detail = response.json()["detail"]
    assert "이미 끝났습니다" in detail
    assert "로비에서 회의 상태를 확인하세요" in detail
    assert "status=" not in detail
    assert "completed" not in detail


# ── 트랙 현황 ──────────────────────────────────────────────────


def test_track_list_shows_consent_and_health(
    client: TestClient, track: dict, meeting: dict
):
    for seq in range(4):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)
    complete(client, track, slices=4, coverage=0.55, capture_confidence=0.7)

    body = client.get(f"/api/meetings/{meeting['meeting_id']}/tracks").json()

    assert body["consent"] == {
        "total": 3,
        "granted": 3,
        "refused": 0,
        "all_confirmed": True,
    }
    assert len(body["tracks"]) == 1
    health = body["tracks"][0]
    assert health["status"] == "unusable"
    assert health["coverage"] == 0.55
    assert health["capture_confidence"] == 0.7


def test_track_list_exposes_refusals(client: TestClient, meeting: dict):
    login_as(client, meeting["user_ids"][0])
    grant_consent(meeting["user_ids"][:2], meeting["meeting_id"])
    grant_consent(meeting["user_ids"][2:], meeting["meeting_id"], consented=False)

    body = client.get(f"/api/meetings/{meeting['meeting_id']}/tracks").json()
    assert body["consent"]["refused"] == 1
    assert body["consent"]["all_confirmed"] is False
    assert body["tracks"] == []


# ══════════════════════════════════════════════════════════════
# 녹음 종료 → 처리 시작
# ══════════════════════════════════════════════════════════════
#
# 이 연결이 없으면 녹음은 저장만 되고 아무 일도 일어나지 않는다.
# 실제로 그 상태였다 — process_meeting_task 를 큐에 넣는 코드가 없었다.


@pytest.fixture
def enqueued(monkeypatch) -> list[int]:
    """큐에 들어간 meeting_id 를 모은다. 브로커 없이 검사한다."""
    calls: list[int] = []
    from teamflow.tasks import dispatch

    monkeypatch.setattr(
        dispatch, "enqueue_meeting_processing", lambda meeting_id: calls.append(meeting_id)
    )
    return calls


def join_and_finish(client: TestClient, meeting: dict, user_index: int, *, slices: int = 1):
    """참여자 한 명이 참가해 청크 하나 올리고 종료한다."""
    track_id = join(client, meeting["meeting_id"], meeting["user_ids"][user_index]).json()[
        "track_id"
    ]
    put_chunk(client, meeting["meeting_id"], track_id, 0)
    return complete(
        client, {"meeting_id": meeting["meeting_id"], "track_id": track_id}, slices=slices
    )


def test_meeting_is_not_queued_while_someone_is_still_recording(
    client: TestClient, meeting: dict, enqueued: list[int]
):
    """⭐ 한 명이라도 녹음 중이면 시작하면 안 된다.

    먼저 처리해 버리면 그 사람 발언이 통째로 빠진 회의록이 나온다.
    """
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    join(client, meeting["meeting_id"], meeting["user_ids"][1])  # 아직 녹음 중

    body = join_and_finish(client, meeting, 0).json()

    assert body["meeting_queued"] is False
    assert "아직 녹음 중" in body["meeting_status"]
    assert enqueued == []


def test_last_participant_to_finish_starts_processing(
    client: TestClient, meeting: dict, enqueued: list[int]
):
    grant_consent(meeting["user_ids"], meeting["meeting_id"])

    assert join_and_finish(client, meeting, 0).json()["meeting_queued"] is False
    assert join_and_finish(client, meeting, 1).json()["meeting_queued"] is False

    last = join_and_finish(client, meeting, 2).json()
    assert last["meeting_queued"] is True
    assert enqueued == [meeting["meeting_id"]]


def test_finishing_first_does_not_start_processing_alone(
    client: TestClient, meeting: dict, enqueued: list[int]
):
    """⭐ 트랙만 세면 첫 번째 사람이 끝내는 순간 시작해 버린다.

    "트랙이 하나 있고 그게 끝났다" 는 맞지만 나머지 두 명은 아직 참가도
    안 했다. 참여자 명단은 **동의 기록**이다.
    """
    grant_consent(meeting["user_ids"], meeting["meeting_id"])

    body = join_and_finish(client, meeting, 0).json()

    assert body["meeting_queued"] is False
    assert "아직 참가하지 않았습니다" in body["meeting_status"]
    assert enqueued == []


def test_processing_is_queued_exactly_once(
    client: TestClient, meeting: dict, enqueued: list[int]
):
    """⭐ 두 번 들어가면 GPU 잡이 두 번 돌고 발화가 중복 저장된다."""
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    for index in range(3):
        join_and_finish(client, meeting, index)
    assert enqueued == [meeting["meeting_id"]]

    # 뒤늦게 /finish 를 눌러도 다시 들어가면 안 된다.
    client.post(f"/api/meetings/{meeting['meeting_id']}/finish")
    assert enqueued == [meeting["meeting_id"]]


def test_meeting_status_moves_to_queued(client: TestClient, meeting: dict, enqueued, engine):
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    for index in range(3):
        join_and_finish(client, meeting, index)

    with Session(engine) as s:
        assert s.get(m.Meeting, meeting["meeting_id"]).status == "queued"


# ── 강제 종료 ──────────────────────────────────────────────────


def test_finish_endpoint_aborts_stale_tracks_and_starts_processing(
    client: TestClient, meeting: dict, enqueued: list[int], engine
):
    """⭐ 브라우저를 그냥 닫은 사람이 있으면 회의가 영영 처리되지 않는다.

    사람이 그 상태를 풀 수 있어야 한다.
    """
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    join_and_finish(client, meeting, 0)
    abandoned = join(client, meeting["meeting_id"], meeting["user_ids"][1]).json()["track_id"]

    body = client.post(f"/api/meetings/{meeting['meeting_id']}/finish").json()

    assert body["aborted_track_ids"] == [abandoned]
    assert body["meeting_queued"] is True
    assert enqueued == [meeting["meeting_id"]]


def test_aborted_track_is_not_marked_completed(
    client: TestClient, meeting: dict, enqueued, engine
):
    """⭐ completed 로 두면 커버리지를 잰 적도 없는데 정상 종료로 보인다.

    그러면 그 사람의 발언량을 측정한 것처럼 취급된다 (docs/05 §4.1.1).
    """
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    abandoned = join(client, meeting["meeting_id"], meeting["user_ids"][0]).json()["track_id"]

    client.post(f"/api/meetings/{meeting['meeting_id']}/finish")

    with Session(engine) as s:
        track = s.get(m.MeetingTrack, abandoned)
        assert track.status == "aborted"
        assert track.ended_at is not None
        assert track.coverage is None, "잰 적이 없으므로 비어 있어야 한다"


def test_finish_is_harmless_when_everyone_already_stopped(
    client: TestClient, meeting: dict, enqueued: list[int]
):
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    for index in range(3):
        join_and_finish(client, meeting, index)
    assert enqueued == [meeting["meeting_id"]]

    body = client.post(f"/api/meetings/{meeting['meeting_id']}/finish").json()

    assert body["aborted_track_ids"] == []
    assert body["meeting_queued"] is False, "이미 큐에 들어갔다"
    assert enqueued == [meeting["meeting_id"]]


def test_finish_on_unknown_meeting_is_404(client: TestClient, meeting: dict):
    login_as(client, meeting["user_ids"][0])
    assert client.post("/api/meetings/99999/finish").status_code == 404


def test_broker_failure_does_not_fail_the_request(client: TestClient, meeting: dict):
    """⭐ 브로커가 죽어도 요청이 실패하면 안 된다.

    녹음은 이미 저장됐다. 여기서 500 을 내면 사용자는 녹음이 날아간 줄 알고
    다시 녹음한다 — 그게 더 나쁘다. 처리는 나중에 다시 걸면 된다.

    (`enqueued` 픽스처를 쓰지 않으므로 실제 dispatch 가 돌고, 브로커가 없어
    실패한다. 그래도 200 이 나와야 한다.)
    """
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    for index in range(2):
        join_and_finish(client, meeting, index)
    response = join_and_finish(client, meeting, 2)  # 이 호출이 큐잉을 시도한다

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["meeting_queued"] is True


# ══════════════════════════════════════════════════════════════
# 보존기간 — 지울 대상을 아무도 만들지 않던 문제
# ══════════════════════════════════════════════════════════════
#
# 매일 04:00 에 도는 `purge-expired-audio` 는 이 저장소에서 유일하게
# "법적 요구사항" 이라고 명시된 잡이다(docs/07 P5). 그런데 그 잡은
# `audio_assets` 만 훑는데 **운영 코드 어디에서도 그 행이 만들어지지
# 않았다.** 잡은 매일 성공하고 `"오디오 0건 삭제"` 를 남긴다 — 로그를
# 보는 사람에게는 "지울 게 없었다" 로 읽힌다. 실제로는 생체인식정보인
# 음성이 30일이 아니라 **무기한** 남아 있었다.


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _assets(track_id: int | None = None) -> list[m.AudioAsset]:
    with db_session.session_scope() as s:
        rows = s.scalars(select(m.AudioAsset)).all()
        return [
            {
                "id": r.id,
                "track_id": r.track_id,
                "storage_key": r.storage_key,
                "kind": r.kind,
                "bytes": r.bytes,
                # SQLite 는 `DateTime(timezone=True)` 를 naive 로 돌려준다
                # (PostgreSQL 은 aware). 테스트에서 산술을 하므로 여기서
                # 맞춰 둔다 — 운영 코드는 SQL 비교만 쓰므로 영향이 없다.
                "retention_until": _aware(r.retention_until),
                "deleted_at": _aware(r.deleted_at),
            }
            for r in rows
            if track_id is None or r.track_id == track_id
        ]


def test_completing_a_track_registers_it_for_deletion(
    client: TestClient, track: dict, engine, audio_root: Path
):
    """⭐ 녹음이 끝나면 **보존기간 관리 대상이 되어야** 한다.

    등록되지 않으면 삭제 잡이 그 파일에 영영 닿지 않는다. 그런데 잡은
    매일 성공하므로 아무도 모른다.
    """
    for seq in range(4):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)
    assert complete(client, track, slices=4).status_code == 200

    rows = _assets(track["track_id"])
    assert len(rows) == 1, "녹음 원본이 보존 대상으로 등록되지 않았습니다"

    asset = rows[0]
    assert asset["kind"] == "raw"
    assert asset["bytes"] == len(CHUNK) * 4
    assert asset["deleted_at"] is None

    # ⭐ storage_key 가 **실제 파일이 있는 곳**을 가리켜야 한다.
    # 안 그러면 삭제 잡이 "이미 없음" 으로 읽고 매일 조용히 성공한다.
    target = audio_root / asset["storage_key"]
    assert target.is_dir(), f"{target} 이 없습니다"
    assert sorted(p.name for p in target.iterdir()) == [
        "000000.chunk",
        "000001.chunk",
        "000002.chunk",
        "000003.chunk",
    ]


def test_retention_clock_uses_the_configured_days(
    client: TestClient, track: dict, engine
):
    """⭐ `raw_audio_retention_days` 를 실제로 읽어야 한다.

    설정값이 선언만 되고 읽는 코드가 0곳이었다 — 값을 바꿔도 아무
    효과가 없었다는 뜻이다.
    """
    from teamflow.config import get_settings

    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert complete(client, track, slices=1).status_code == 200

    asset = _assets(track["track_id"])[0]
    days = (asset["retention_until"] - datetime.now(UTC)).days
    expected = get_settings().raw_audio_retention_days
    # 하루 오차는 허용한다 — 지금 시각과 등록 시각이 다르다.
    assert expected - 1 <= days <= expected, f"{days}일 (설정: {expected}일)"


def test_registering_twice_does_not_create_two_expiry_clocks(
    client: TestClient, track: dict, engine
):
    """⭐ 종료 요청은 재시도된다 — 두 번 등록되면 안 된다.

    두 행이 같은 디렉터리를 가리키면 **먼저 온 쪽이 지운 뒤 나중 것이
    실패로 남는다.** 잡의 실패 카운트가 매일 올라가는데 원인은 자기
    자신이다.
    """
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert complete(client, track, slices=1).status_code == 200
    first = _assets(track["track_id"])

    # 프런트가 응답을 못 받아 다시 보낸 경우.
    complete(client, track, slices=1)

    second = _assets(track["track_id"])
    assert len(second) == 1
    assert second[0]["id"] == first[0]["id"]


def test_a_track_with_no_chunks_is_not_registered(
    client: TestClient, track: dict, engine
):
    """청크가 하나도 안 올라온 트랙은 지울 것이 없다.

    등록하면 삭제 잡이 매번 "파일 없음" 을 세고, 그 숫자가 진짜 유실과
    섞인다.
    """
    assert complete(client, track, slices=1).status_code == 200
    assert _assets(track["track_id"]) == []


def test_force_finished_tracks_are_registered_too(
    client: TestClient, meeting: dict, engine
):
    """⭐ 강제 종료한 트랙도 등록해야 한다.

    쓸 수 없는 녹음이어도 **파일은 디스크에 있고, 그건 지워야 할
    개인정보다.** 브라우저를 그냥 닫은 사람이 딱 이 경우다.
    """
    grant_consent(meeting["user_ids"], meeting["meeting_id"])
    joined = join(client, meeting["meeting_id"], meeting["user_ids"][0]).json()
    put_chunk(client, meeting["meeting_id"], joined["track_id"], 0)

    login_as(client, meeting["user_ids"][0])
    response = client.post(f"/api/meetings/{meeting['meeting_id']}/finish")
    assert response.status_code == 200, response.text
    assert joined["track_id"] in response.json()["aborted_track_ids"]

    rows = _assets(joined["track_id"])
    assert len(rows) == 1, "강제 종료한 트랙의 원본이 등록되지 않았습니다"


def test_the_purge_job_actually_deletes_what_recording_registered(
    client: TestClient, track: dict, engine, audio_root: Path
):
    """⭐ 녹음 → 등록 → 삭제가 **한 줄로 이어져야** 한다.

    이 테스트가 이 파일에서 가장 중요하다. 기존 삭제 테스트들은
    `m.AudioAsset(...)` 을 손으로 만들어 넣고 검증했으므로, **녹음이
    실제로 그 행을 만드는지는 한 번도 확인하지 않았다.** 구간별로는
    전부 맞는데 사이가 끊겨 있던, 이 저장소의 대표적인 결함 유형이다.
    """
    from teamflow.jobs.retention import purge_expired_audio

    for seq in range(3):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)
    assert complete(client, track, slices=3).status_code == 200

    asset = _assets(track["track_id"])[0]
    target = audio_root / asset["storage_key"]
    assert target.is_dir()

    # 보존기간이 지난 뒤로 시계를 옮긴다.
    later = asset["retention_until"] + timedelta(seconds=1)
    with db_session.session_scope() as s:
        report = purge_expired_audio(s, storage_root=audio_root, now=later)

    assert report.failed == {}, report.failed
    assert report.deleted_assets == [asset["id"]]
    assert report.freed_bytes == len(CHUNK) * 3
    assert not target.exists(), "파일이 아직 디스크에 있습니다"
    assert _assets(track["track_id"])[0]["deleted_at"] is not None


def test_the_purge_job_leaves_unexpired_recordings_alone(
    client: TestClient, track: dict, engine, audio_root: Path
):
    """아직 안 지난 것은 건드리지 않는다 — 회의 중에 지워지면 안 된다."""
    from teamflow.jobs.retention import purge_expired_audio

    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert complete(client, track, slices=1).status_code == 200
    asset = _assets(track["track_id"])[0]

    with db_session.session_scope() as s:
        report = purge_expired_audio(s, storage_root=audio_root, now=datetime.now(UTC))

    assert report.deleted_assets == []
    assert (audio_root / asset["storage_key"]).is_dir()


# ══════════════════════════════════════════════════════════════
# 개인 삭제 요청 (docs/07 P6) — 구현체는 있는데 부를 방법이 없던 것
# ══════════════════════════════════════════════════════════════


def _project_id(meeting_id: int) -> int:
    with db_session.session_scope() as s:
        return s.get(m.Meeting, meeting_id).project_id


def test_i_can_delete_my_own_recording(
    client: TestClient, track: dict, engine, audio_root: Path
):
    """⭐ 개인정보보호법상 삭제 요청권을 실행할 방법이 있어야 한다.

    `revoke_user_data` 는 구현돼 있고 테스트도 있었는데 **부르는 곳이
    한 곳도 없었다.** 요청이 들어오면 사람이 DB 를 직접 손봐야 했다.
    """
    for seq in range(3):
        put_chunk(client, track["meeting_id"], track["track_id"], seq)
    assert complete(client, track, slices=3).status_code == 200

    asset = _assets(track["track_id"])[0]
    target = audio_root / asset["storage_key"]
    assert target.is_dir()

    project_id = _project_id(track["meeting_id"])
    response = client.post(f"/api/projects/{project_id}/me/data")
    assert response.status_code == 200, response.text

    body = response.json()
    assert body["deleted_assets"] == 1
    assert body["failed"] == {}
    assert not target.exists(), "파일이 아직 디스크에 있습니다"
    assert _assets(track["track_id"])[0]["deleted_at"] is not None


def test_nobody_else_can_delete_my_recording(
    client: TestClient, track: dict, meeting: dict, engine, audio_root: Path
):
    """⭐ 남이 대신 지울 수 없다 — 기여도 근거를 남이 없앨 수 있다.

    동의와 같은 성격이다. `ConsentIn` 에서 `user_id` 를 뺀 것과 같은 이유다.
    """
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert complete(client, track, slices=1).status_code == 200
    asset = _assets(track["track_id"])[0]

    # 같은 팀의 **다른 사람**으로 로그인한다.
    login_as(client, meeting["user_ids"][1])
    project_id = _project_id(track["meeting_id"])
    response = client.post(f"/api/projects/{project_id}/me/data")

    # 요청 자체는 성공하지만 **자기 것만** 지운다 — 그 사람은 녹음이 없다.
    assert response.status_code == 200, response.text
    assert response.json()["deleted_assets"] == 0
    assert (audio_root / asset["storage_key"]).is_dir(), "남의 녹음이 지워졌습니다"
    assert _assets(track["track_id"])[0]["deleted_at"] is None


def test_outsiders_cannot_touch_the_project_at_all(
    client: TestClient, track: dict, engine
):
    """외부인은 403. 프로젝트 존재 여부조차 알려 주지 않는다."""
    with db_session.session_scope() as s:
        outsider = m.User(name="외부인", email="out@example.com")
        s.add(outsider)
        s.flush()
        outsider_id = outsider.id

    login_as(client, outsider_id)
    project_id = _project_id(track["meeting_id"])
    assert client.post(f"/api/projects/{project_id}/me/data").status_code == 403


def test_deleting_leaves_the_transcript_and_says_so(
    client: TestClient, track: dict, engine
):
    """⭐ 전사 텍스트는 남기고, **남는다고 말한다.**

    그건 다른 참석자의 회의록이기도 하다 — 한 사람의 요청으로 팀 전체의
    회의 기록이 사라지면 안 된다. 다만 사람이 "다 지워졌다" 고 오해하면
    안 되므로 무엇이 남는지 응답에 적는다.
    """
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert complete(client, track, slices=1).status_code == 200

    project_id = _project_id(track["meeting_id"])
    body = client.post(f"/api/projects/{project_id}/me/data").json()

    assert body["kept"], "무엇이 남는지 말하지 않습니다"
    assert any("전사" in item for item in body["kept"])


def test_deleting_nothing_does_not_claim_success(
    client: TestClient, track: dict, engine
):
    """⭐ "0건 삭제" 를 성공으로만 답하면 사람은 지워진 줄 안다.

    이 저장소에서 반복해서 나온 "없는 것을 빈 것으로 답하는" 결함이다.
    """
    project_id = _project_id(track["meeting_id"])
    body = client.post(f"/api/projects/{project_id}/me/data").json()

    assert body["deleted_assets"] == 0
    assert "없습니다" in body["message"]


def test_deletion_leaves_an_audit_trail(client: TestClient, track: dict, engine):
    """⭐ 삭제는 감사 대상이다.

    원본이 지워지면 그 사람의 회의 기여가 **측정 불가**가 되는데, 화면에서
    그건 "폰이 죽어서 못 쟀다" 와 똑같이 보인다. 감사 로그가 그 둘을
    구분할 수 있는 유일한 흔적이다.
    """
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert complete(client, track, slices=1).status_code == 200

    project_id = _project_id(track["meeting_id"])
    assert client.post(f"/api/projects/{project_id}/me/data").status_code == 200

    with db_session.session_scope() as s:
        logs = s.scalars(
            select(m.AuditLog).where(m.AuditLog.action == "user_data_revoked")
        ).all()
        assert len(logs) == 1
        assert logs[0].project_id == project_id


def test_deleting_my_recording_shows_up_as_unmeasurable_not_zero(
    client: TestClient, track: dict, engine
):
    """⭐ 삭제 → 기여도 화면이 **한 줄로 이어져야** 한다.

    원본을 지워도 트랙 행은 `completed` 로 남는다. 그래서 기여도 계산은
    그걸 **정상 측정된 트랙으로 센다** — 재처리하면 발화가 0건이라
    "말을 안 한 사람" 이 된다. 이 시스템이 가장 하지 말아야 할 일이다.

    그리고 사유가 **구분돼야** 한다. "녹음이 끊겼습니다" 는 다음 회의에
    화면을 켜 두면 고쳐지지만, 삭제 요청은 그렇지 않다.
    """
    put_chunk(client, track["meeting_id"], track["track_id"], 0)
    assert complete(client, track, slices=1).status_code == 200

    project_id = _project_id(track["meeting_id"])

    # 삭제 전에는 아무 표시도 없다.
    before = client.get(f"/api/projects/{project_id}/contributions").json()
    assert all(not member["measurement_gaps"] for member in before["members"])

    assert client.post(f"/api/projects/{project_id}/me/data").status_code == 200

    after = client.get(f"/api/projects/{project_id}/contributions").json()
    flagged = [mem for mem in after["members"] if mem["measurement_gaps"]]
    assert flagged, "삭제한 사람이 측정 불가로 표시되지 않았습니다"

    reason = flagged[0]["measurement_gaps"][0]["reason"]
    assert "본인 요청" in reason, reason
    assert "끊" not in reason, reason


def test_track_health_carries_where_the_recording_dropped(engine, meeting):
    """⭐ **"42% 가 비었다" 와 "12분에 끊겼다" 는 다른 말입니다.**

    화면이 운행도표를 그리려면 구멍의 **위치**가 필요합니다. 총량만
    주면 비율 막대밖에 못 그리고, 사람은 언제 확인해야 하는지 알 수
    없습니다.

    ⚠️ 새 계산이 아니라 **이미 저장돼 있던 값을 내보내는 것**입니다.
    """
    from teamflow.services import recording_service

    gap = {
        "reason": "recorder_stalled",
        "startMs": 700_000,
        "endMs": 1_100_000,
        "durationMs": 400_000,
    }
    with db_session.session_scope() as s:
        track = m.MeetingTrack(
            meeting_id=meeting["meeting_id"],
            user_id=meeting["user_ids"][0],
            started_at=NOW,
            ended_at=NOW + timedelta(minutes=30),
            status="unusable",
            coverage=0.42,
            total_gap_ms=400_000,
            gaps=[gap],
        )
        s.add(track)

    with db_session.session_scope() as s:
        rows = recording_service.track_health(s, meeting["meeting_id"])

    mine = next(r for r in rows if r["user_id"] == meeting["user_ids"][0])
    assert mine["gaps"] == [gap]
    # 위치를 백분율로 바꾸려면 트랙이 언제 시작·종료했는지도 필요합니다.
    assert mine["started_at"] is not None
    assert mine["ended_at"] is not None


def test_track_health_gives_an_empty_list_not_null_when_there_are_no_gaps(engine, meeting):
    """⚠️ `null` 을 주면 화면이 `.map` 에서 죽습니다. 끊긴 적이 없는
    트랙은 **빈 목록**이지 모르는 것이 아닙니다."""
    from teamflow.services import recording_service

    with db_session.session_scope() as s:
        s.add(
            m.MeetingTrack(
                meeting_id=meeting["meeting_id"],
                user_id=meeting["user_ids"][1],
                started_at=NOW,
                status="recording",
            )
        )

    with db_session.session_scope() as s:
        rows = recording_service.track_health(s, meeting["meeting_id"])
    assert rows
    assert all(isinstance(r["gaps"], list) for r in rows)


def test_track_health_says_how_long_a_recording_track_has_been_quiet(engine, meeting):
    """⭐ **로비가 회의 중에 죽은 폰을 못 찾고 있었습니다** (결함 83).

    `coverage` 와 `total_gap_ms` 는 `complete_track` 에서만 채워집니다.
    즉 녹음 중에는 언제나 NULL 입니다. 그래서 화면의 `verdictOf` 에 있는
    `broken`·`at_risk` 가지가 **회의가 끝나기 전에는 한 번도 못 탔고**,
    조각이 한 개도 안 오는 트랙까지 "녹음 중" 으로 보였습니다.

    로비의 존재 이유가 회의 **중에** 망가지는 폰을 찾는 것인데, 그걸 할 수
    있는 시점이 회의가 끝난 뒤였습니다. 그때는 그 회의를 못 살립니다.

    ⚠️ 시간은 **서버가 잽니다.** 조각의 `client_at_ms` 는 녹음하는 폰의
    시계 기준이라, 로비를 보는 사람의 브라우저에서 빼면 시계가 어긋난
    만큼 전부 죽은 것으로 보이거나 전부 멀쩡한 것으로 보입니다.
    """
    from teamflow.services import recording_service

    with db_session.session_scope() as s:
        s.add(
            m.MeetingTrack(
                meeting_id=meeting["meeting_id"],
                user_id=meeting["user_ids"][0],
                started_at=recording_service.now_utc() - timedelta(minutes=7),
                status="recording",
                gaps=[],
            )
        )

    with db_session.session_scope() as s:
        (row,) = recording_service.track_health(s, meeting["meeting_id"])

    # 회의 중인 트랙이 정확히 어떤 모습인지 못 박아 둔다 — 이 셋이 NULL 이라는
    # 사실이 결함 83 의 원인이었다.
    assert row["coverage"] is None
    assert row["total_gap_ms"] is None
    assert row["status"] == "recording"

    assert row["chunk_count"] == 0, "조각이 한 개도 안 왔다"
    assert row["silent_ms"] is not None, "회의 중에는 반드시 잰 값을 줘야 한다"
    assert row["silent_ms"] >= 6 * 60_000, row["silent_ms"]


def test_track_health_measures_quiet_from_the_last_chunk_not_the_start(engine, meeting):
    """조각이 오고 있으면 **마지막 조각**이 기준이다.

    시작 시각으로 재면 한 시간짜리 회의에서 멀쩡히 녹음 중인 폰이
    "1시간째 소식 없음" 으로 보입니다.
    """
    from teamflow.services import recording_service

    with db_session.session_scope() as s:
        track = m.MeetingTrack(
            meeting_id=meeting["meeting_id"],
            user_id=meeting["user_ids"][0],
            started_at=recording_service.now_utc() - timedelta(minutes=45),
            status="recording",
            gaps=[],
        )
        s.add(track)
        s.flush()
        s.add(
            m.TrackChunk(
                track_id=track.id,
                seq=0,
                bytes=1024,
                client_at_ms=0,
                received_at=recording_service.now_utc() - timedelta(seconds=4),
            )
        )

    with db_session.session_scope() as s:
        (row,) = recording_service.track_health(s, meeting["meeting_id"])

    assert row["chunk_count"] == 1
    assert row["silent_ms"] is not None
    assert row["silent_ms"] < 30_000, f"방금 조각이 왔는데 {row['silent_ms']}ms 로 쟀다"


def test_track_health_does_not_measure_quiet_for_finished_tracks(engine, meeting):
    """끝난 트랙에 `silent_ms` 를 주면 화면이 그걸로 판단할 수 있다.

    종료된 트랙은 서버가 실제 청크로 커버리지를 다시 계산한 뒤라, 판단
    근거가 이미 있습니다. 뜻이 없는 값은 **주지 않습니다** — 있으면 언젠가
    누가 씁니다.
    """
    from teamflow.services import recording_service

    with db_session.session_scope() as s:
        s.add(
            m.MeetingTrack(
                meeting_id=meeting["meeting_id"],
                user_id=meeting["user_ids"][0],
                started_at=NOW,
                ended_at=NOW + timedelta(minutes=30),
                status="completed",
                coverage=0.98,
                total_gap_ms=0,
                gaps=[],
            )
        )

    with db_session.session_scope() as s:
        (row,) = recording_service.track_health(s, meeting["meeting_id"])

    assert row["silent_ms"] is None
