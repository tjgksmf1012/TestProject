"""녹음 청크 파일 저장.

docs/03-시스템-아키텍처.md §3, docs/07-법적-윤리-요구사항.md P4

폰이 5초마다 청크 하나를 올린다. 회의가 끝나면 이어 붙여 트랙 원본이 된다.

## 설계 규칙

**경로에 사용자 입력이 들어가지 않는다.**
`meeting_id`, `track_id`, `seq` 세 정수로만 경로를 만든다. 파일명이나
`storage_key` 를 받아서 쓰면 `../` 하나로 임의 파일을 덮어쓸 수 있다.
(`jobs/retention.py` 에서 같은 문제를 이미 한 번 다뤘다.)

**쓰기는 원자적으로 한다.**
업로드 도중 연결이 끊기면 반쪽짜리 파일이 남는다. 서버는 그걸 정상 청크로
알고, 나중에 이어 붙이면 그 자리에서 오디오가 깨진다. 임시 파일에 다 쓰고
`os.replace` 로 바꾼다 — 같은 파일시스템 안에서는 원자적이다.

**같은 seq 를 다시 받으면 덮어쓴다.**
업로드 큐가 재시도하면 같은 청크가 두 번 올 수 있다. PUT 이라 멱등이어야
하고, 덮어쓰기가 곧 멱등이다.
"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from teamflow.config import get_settings
from teamflow.storage.blob import VercelBlobStorage, get_vercel_blob_storage

# 청크 하나의 상한. Opus 32kbps × 5초 ≈ 20KB 이므로 2MB 면 충분히 넉넉하다.
# 상한이 없으면 디스크가 찰 때까지 아무나 밀어넣을 수 있다.
MAX_CHUNK_BYTES = 2 * 1024 * 1024
_ENC_MAGIC_V1 = b"TFGCM1:"
_ENC_MAGIC_V2 = b"TFGCM2:"
_ENC_MAGIC = _ENC_MAGIC_V1  # 기존 테스트 호환 별칭
_ENC_OVERHEAD = len(_ENC_MAGIC_V2) + 12 + 16  # 7B magic + 12B nonce + 16B GCM tag
_REPLACE_LOCKS = tuple(Lock() for _ in range(64))


def _atomic_replace(source: Path, target: Path) -> None:
    # Windows는 동시에 같은 파일을 교체하면 고유 임시 이름이어도 거절합니다.
    # 짧은 교체만 직렬화하고, 다른 프로세스/바이러스 검사기의 일시 점유는 재시도합니다.
    with _REPLACE_LOCKS[hash(str(target.resolve())) % len(_REPLACE_LOCKS)]:
        for attempt in range(7):
            try:
                os.replace(source, target)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 6:
                    raise
                time.sleep(0.005 * 2**attempt)


def _derive_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _chunk_aad(meeting_id: int | None, track_id: int | None, seq: int | None) -> bytes | None:
    if meeting_id is None or track_id is None or seq is None:
        return None
    return f"m:{int(meeting_id)}|t:{int(track_id)}|s:{int(seq)}".encode("ascii")


def _maybe_encrypt(
    data: bytes,
    *,
    meeting_id: int | None = None,
    track_id: int | None = None,
    seq: int | None = None,
) -> bytes:
    settings = get_settings()
    secret = (settings.audio_encryption_secret or "").strip()
    if not secret:
        if settings.is_production:
            raise ValueError(
                "운영 환경에서 녹음을 저장하려면 AUDIO_ENCRYPTION_SECRET 설정이 필요합니다"
            )
        return data
    key = _derive_key(secret)
    aesgcm = AESGCM(key)
    nonce = os.urandom(12)  # NIST SP 800-38D 권장 96비트 nonce
    aad = _chunk_aad(meeting_id, track_id, seq)
    magic = _ENC_MAGIC_V2 if aad is not None else _ENC_MAGIC_V1
    ciphertext = aesgcm.encrypt(nonce, data, aad)
    return magic + nonce + ciphertext


def _maybe_decrypt(
    raw: bytes,
    *,
    meeting_id: int | None = None,
    track_id: int | None = None,
    seq: int | None = None,
) -> bytes:
    if raw.startswith(_ENC_MAGIC_V2):
        magic = _ENC_MAGIC_V2
        aad = _chunk_aad(meeting_id, track_id, seq)
    elif raw.startswith(_ENC_MAGIC_V1):
        magic = _ENC_MAGIC_V1
        aad = None
    else:
        return raw
    secret = (get_settings().audio_encryption_secret or "").strip()
    if not secret:
        raise ValueError(
            "암호화된 녹음을 복호화하려면 AUDIO_ENCRYPTION_SECRET 설정이 필요합니다"
        )
    body = raw[len(magic) :]
    if len(body) < 28:  # 12B nonce + 16B tag
        raise ValueError("손상된 암호화 녹음 조각입니다")
    nonce = body[:12]
    ciphertext = body[12:]
    key = _derive_key(secret)
    aesgcm = AESGCM(key)
    try:
        return aesgcm.decrypt(nonce, ciphertext, aad)
    except Exception as exc:
        raise ValueError("암호화 녹음 복호화 또는 무결성 검증에 실패했습니다") from exc


@dataclass(frozen=True, slots=True)
class ChunkStore:
    """청크 파일의 위치를 정하고 읽고 쓴다.

    기본값(`STORAGE_BACKEND=local`)은 로컬 디스크에 원자적으로 기록하고,
    `STORAGE_BACKEND=vercel_blob` 또는 명시적 `blob` 주입 시 Vercel Blob Private
    스토리지에 동일한 결정적 키로 저장·조회한다.
    """

    root: Path
    blob: VercelBlobStorage | None = None

    def _active_blob(self) -> VercelBlobStorage | None:
        return self.blob if self.blob is not None else get_vercel_blob_storage()

    def chunk_blob_key(self, meeting_id: int, track_id: int, seq: int) -> str:
        if seq < 0:
            raise ValueError("seq 는 0 이상이어야 합니다")
        return f"{self.storage_key(meeting_id, track_id)}/{int(seq):06d}.chunk"

    def track_dir(self, meeting_id: int, track_id: int) -> Path:
        # int 로 강제한다. 문자열이 들어오면 여기서 터지는 게 맞다.
        return self.root / "meetings" / str(int(meeting_id)) / "tracks" / str(int(track_id))

    def storage_key(self, meeting_id: int, track_id: int) -> str:
        """`audio_assets.storage_key` 에 넣을 값. 루트 기준 상대 경로.

        보존기간 삭제(`jobs/retention.py`)가 이 문자열로 지울 대상을
        찾습니다. 절대 경로를 넣으면 루트가 바뀌었을 때 **엉뚱한 곳을
        지우거나 아무것도 못 지웁니다** — 둘 다 조용합니다.

        트랙 하나가 한 자산입니다. 청크 파일 하나하나를 등록하면 1시간
        회의 한 트랙에 720행이 생기는데, 보존 정책의 단위는 청크가 아니라
        "원본 오디오" 입니다 (docs/07 §2.4).
        """
        return f"meetings/{int(meeting_id)}/tracks/{int(track_id)}"

    # ⚠️ **여기에는 삭제가 없습니다. 삭제는 `jobs/retention.py` 한 곳입니다**
    # (결함 116).
    #
    # 예전에는 `delete_track(meeting_id, track_id)` 가 있었고 독스트링이
    # **"보존기간이 지난 원본을 실제로 없애는 유일한 경로"** 라고
    # 단언했습니다. 실제로는 부르는 곳이 **0곳**이었고, 진짜 삭제는
    # `retention._safe_remove` 가 `storage_key` 로 하고 있었습니다.
    # 지우는 코드가 **두 벌**이었고, 그중 한 벌만 살아 있었습니다.
    #
    # 남은 쪽이 맞습니다. 보존기간 삭제의 입력은 `audio_assets` 행이라
    # 손에 있는 것은 정수 둘이 아니라 `storage_key` 문자열이고, 그 문자열은
    # **DB 에서 옵니다** — `../` 가 섞여 들어올 수 있으므로 저장 루트 밖을
    # 거부하는 검사가 붙어야 합니다. 여기 있던 사본에는 그 검사가 없었고,
    # 있을 필요도 없었습니다(정수로만 경로를 만드니까). 두 벌을 합치면
    # 그 차이가 지워집니다.
    #
    # 이 클래스가 경로의 **주인**인 것은 그대로입니다 — `storage_key` 가
    # 그 다리입니다.

    def chunk_path(self, meeting_id: int, track_id: int, seq: int) -> Path:
        if seq < 0:
            raise ValueError("seq 는 0 이상이어야 합니다")
        # 6자리 0채움 — 파일명 정렬이 곧 seq 정렬이 된다
        return self.track_dir(meeting_id, track_id) / f"{int(seq):06d}.chunk"

    def write(self, meeting_id: int, track_id: int, seq: int, data: bytes) -> Path:
        """청크를 원자적으로 쓴다. 같은 seq 면 덮어쓴다."""
        if len(data) == 0:
            raise ValueError("빈 청크는 저장하지 않습니다")
        if len(data) > MAX_CHUNK_BYTES:
            raise ValueError(f"청크가 너무 큽니다 ({len(data)} > {MAX_CHUNK_BYTES})")

        encrypted = _maybe_encrypt(data, meeting_id=meeting_id, track_id=track_id, seq=seq)
        path = self.chunk_path(meeting_id, track_id, seq)
        blob = self._active_blob()
        if blob is not None:
            blob.put_bytes(
                self.chunk_blob_key(meeting_id, track_id, seq),
                encrypted,
                content_type="application/octet-stream",
            )
            return path

        path.parent.mkdir(parents=True, exist_ok=True)

        # 같은 프로세스의 동시 재시도도 서로 다른 임시 파일을 씁니다.
        tmp = path.with_suffix(f".part.{os.getpid()}.{uuid4().hex}")
        try:
            tmp.write_bytes(encrypted)
            _atomic_replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return path

    def stored_seqs(self, meeting_id: int, track_id: int) -> list[int]:
        """실제 저장소(디스크 또는 Vercel Blob)에 있는 seq 목록.

        DB 가 아니라 **실물 저장소**를 본다. DB 커밋과 파일 쓰기 사이에서
        죽으면 둘이 어긋나는데, 이때 없는 파일을 "가지고 있다"고 답하면
        클라이언트가 다시 올릴 기회를 잃는다. 재개 판단은 실물 기준이어야 한다.
        """
        blob = self._active_blob()
        if blob is not None:
            prefix = f"{self.storage_key(meeting_id, track_id)}/"
            seqs: list[int] = []
            for item in blob.list_blobs(prefix):
                name = item.pathname.rsplit("/", 1)[-1]
                if not name.endswith(".chunk"):
                    continue
                try:
                    seqs.append(int(name[: -len(".chunk")]))
                except ValueError:
                    continue
            return sorted(seqs)

        directory = self.track_dir(meeting_id, track_id)
        if not directory.is_dir():
            return []
        seqs = []
        for entry in directory.glob("*.chunk"):
            try:
                seqs.append(int(entry.stem))
            except ValueError:
                continue
        return sorted(seqs)

    def read(self, meeting_id: int, track_id: int, seq: int) -> bytes:
        blob = self._active_blob()
        if blob is not None:
            raw = blob.get_bytes(self.chunk_blob_key(meeting_id, track_id, seq))
            return _maybe_decrypt(raw, meeting_id=meeting_id, track_id=track_id, seq=seq)
        raw = self.chunk_path(meeting_id, track_id, seq).read_bytes()
        return _maybe_decrypt(raw, meeting_id=meeting_id, track_id=track_id, seq=seq)

    def total_bytes(self, meeting_id: int, track_id: int) -> int:
        blob = self._active_blob()
        if blob is not None:
            prefix = f"{self.storage_key(meeting_id, track_id)}/"
            return sum(
                item.size
                for item in blob.list_blobs(prefix)
                if item.pathname.endswith(".chunk")
            )
        directory = self.track_dir(meeting_id, track_id)
        if not directory.is_dir():
            return 0
        return sum(p.stat().st_size for p in directory.glob("*.chunk"))

    def total_plaintext_bytes(self, meeting_id: int, track_id: int) -> int:
        """복호화 후 스트리밍되는 평문 총 바이트 수 (`Content-Length` / `Range` 용).

        암호화(`TFGCM1:`) 저장 시 청크마다 +35B(헤더+nonce+tag)가 붙으므로
        저장 크기를 그대로 HTTP `Content-Length` 로 보내면 브라우저가
        `ERR_CONTENT_LENGTH_MISMATCH` 로 재생을 끊는다.
        """
        blob = self._active_blob()
        if blob is not None:
            return sum(
                len(self.read(meeting_id, track_id, seq))
                for seq in self.stored_seqs(meeting_id, track_id)
            )
        directory = self.track_dir(meeting_id, track_id)
        if not directory.is_dir():
            return 0
        total = 0
        for p in directory.glob("*.chunk"):
            size = p.stat().st_size
            if size >= _ENC_OVERHEAD:
                with p.open("rb") as fh:
                    head = fh.read(len(_ENC_MAGIC_V2))
                if head in (_ENC_MAGIC_V1, _ENC_MAGIC_V2):
                    total += size - _ENC_OVERHEAD
                    continue
            total += size
        return total

    def concatenate(self, meeting_id: int, track_id: int, target: Path) -> int:
        """청크를 seq 순서로 이어 붙인다.

        ⚠️ **이건 공백을 메우지 않는다.** 중간에 빠진 seq 가 있으면 그 자리가
        그냥 사라지고 뒤가 앞당겨진다. 무음 패딩은 타임라인 정보가 있어야
        가능하므로 상위 계층에서 처리한다 (docs/04 §2.6).
        여기서는 **빠진 seq 를 그대로 돌려주는 것**까지만 한다.
        """
        target.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        tmp = target.with_suffix(f".part.{os.getpid()}.{uuid4().hex}")
        try:
            with tmp.open("wb") as out:
                for seq in self.stored_seqs(meeting_id, track_id):
                    out.write(self.read(meeting_id, track_id, seq))
                    written += 1
            _atomic_replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return written


def missing_seqs(stored: list[int], expected_count: int) -> list[int]:
    """0..expected_count-1 중 없는 seq. 타임라인 공백 계산의 입력이다."""
    have = set(stored)
    return [seq for seq in range(expected_count) if seq not in have]
