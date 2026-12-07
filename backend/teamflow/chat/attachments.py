"""채팅 이미지·파일 첨부 검증 및 디스크 저장 (요구사항 정의서 §7 `CHAT-006·007`).

## 설계 규칙

1. **확장자·Content-Type 을 믿지 않습니다.** 바이트 시그니처(매직 바이트)로
   실제 파일 형식을 판별합니다. SVG·HTML·스크립트·실행 파일은 차단합니다.
2. **경로에 사용자 입력을 넣지 않습니다.** 디스크 경로는
   `projects/{project_id}/channels/{channel_id}/{attachment_id}.bin` 으로만
   조합해 경로 탈출(`../`)을 원천 차단합니다.
3. **쓰기는 원자적으로 합니다.** 임시 파일에 다 쓰고 `os.replace` 로 교체합니다.
4. **기여도·회의·오디오 모듈을 import 하지 않습니다** (`test_chat_is_not_measured.py`).
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

from teamflow.storage.blob import (
    BlobStorageError,
    VercelBlobStorage,
    get_vercel_blob_storage,
    validate_relative_blob_key,
)

#: 이미지 첨부 최대 크기 (4 MiB — Vercel 서버리스 요청/응답 4.5 MB 상한 안전 여백).
#: 프런트 `lib/chat/attachments.ts` 와 짝입니다.
MAX_IMAGE_BYTES = 4 * 1024 * 1024

#: 일반 파일 첨부 최대 크기 (4 MiB — Vercel 서버리스 요청/응답 4.5 MB 상한 안전 여백).
#: 프런트 `lib/chat/attachments.ts` 와 짝입니다.
MAX_FILE_BYTES = 4 * 1024 * 1024

#: 원본 파일명 최대 길이.
MAX_FILENAME_CHARS = 120

_REPLACE_LOCKS = tuple(Lock() for _ in range(64))

_OFFICE_ZIP_MIME: dict[str, str] = {
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

_TEXT_MIME: dict[str, str] = {
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
}

#: 인라인 표시를 허용하는 안전한 래스터 이미지 MIME.
INLINE_IMAGE_MIMES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif"}
)

_FORBIDDEN_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".svg",
        ".svgz",
        ".html",
        ".htm",
        ".xhtml",
        ".js",
        ".mjs",
        ".cjs",
        ".exe",
        ".dll",
        ".bat",
        ".cmd",
        ".ps1",
        ".sh",
        ".jar",
        ".apk",
    }
)

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class AttachmentError(ValueError):
    """허용되지 않는 첨부 파일 또는 저장 오류."""


@dataclass(frozen=True, slots=True)
class DetectedAttachment:
    """매직 바이트 검증을 통과한 첨부 메타데이터."""

    kind: str  # "image" | "file"
    mime_type: str
    filename: str
    size_bytes: int
    sha256: str


def sanitize_filename(raw: str) -> str:
    """경로 구분자·제어문자를 걷어낸 안전한 표시용 파일명."""
    base = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _CONTROL_CHARS.sub("", base).strip().lstrip(".")
    if not cleaned:
        return "attachment"
    if len(cleaned) <= MAX_FILENAME_CHARS:
        return cleaned
    stem, dot, ext = cleaned.rpartition(".")
    if dot and len(ext) <= 12:
        keep = max(1, MAX_FILENAME_CHARS - len(ext) - 1)
        return f"{stem[:keep]}.{ext}"
    return cleaned[:MAX_FILENAME_CHARS]


def _extension(filename: str) -> str:
    _, dot, ext = filename.rpartition(".")
    return f".{ext.lower()}" if dot else ""


def _looks_like_markup_or_script(data: bytes) -> bool:
    head = data[:512].lstrip(b"\xef\xbb\xbf").lstrip().lower()
    return (
        head.startswith(b"<svg")
        or head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<script")
        or (head.startswith(b"<?xml") and b"<svg" in data[:2048].lower())
    )


def sniff_attachment(data: bytes, filename: str) -> DetectedAttachment:
    """바이트 시그니처로 형식을 판별하고 크기 상한을 확인한다."""
    if not data:
        raise AttachmentError("빈 파일은 올릴 수 없습니다")
    if len(data) > MAX_FILE_BYTES:
        raise AttachmentError(
            f"파일은 {MAX_FILE_BYTES // (1024 * 1024)}MB 까지 올릴 수 있습니다"
        )

    safe_name = sanitize_filename(filename)
    ext = _extension(safe_name)
    if ext in _FORBIDDEN_EXTENSIONS:
        raise AttachmentError("보안상 올릴 수 없는 파일 형식입니다")

    # 실행 파일·스크립트·SVG/HTML 매직 바이트 차단
    if (
        data.startswith((b"MZ", b"\x7fELF", b"#!"))
        or _looks_like_markup_or_script(data)
    ):
        raise AttachmentError("보안상 올릴 수 없는 파일 형식입니다")

    kind: str
    mime: str
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        kind, mime = "image", "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        kind, mime = "image", "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        kind, mime = "image", "image/gif"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        kind, mime = "image", "image/webp"
    elif data.startswith(b"%PDF-"):
        kind, mime = "file", "application/pdf"
    elif data.startswith(b"PK\x03\x04"):
        if ext not in _OFFICE_ZIP_MIME:
            raise AttachmentError("ZIP·문서(.zip, .docx, .xlsx, .pptx) 파일만 허용합니다")
        kind, mime = "file", _OFFICE_ZIP_MIME[ext]
    elif ext in _TEXT_MIME:
        if b"\x00" in data:
            raise AttachmentError("텍스트 파일 형식이 올바르지 않습니다")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AttachmentError("UTF-8 텍스트 파일만 올릴 수 있습니다") from exc
        kind, mime = "file", _TEXT_MIME[ext]
    else:
        raise AttachmentError(
            "지원하지 않는 파일 형식입니다 — PNG·JPEG·WebP·GIF 이미지나 "
            "PDF·ZIP·문서·텍스트 파일만 올릴 수 있습니다"
        )

    if kind == "image" and len(data) > MAX_IMAGE_BYTES:
        raise AttachmentError(
            f"이미지는 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 까지 올릴 수 있습니다"
        )

    digest = hashlib.sha256(data).hexdigest()
    return DetectedAttachment(
        kind=kind,
        mime_type=mime,
        filename=safe_name,
        size_bytes=len(data),
        sha256=digest,
    )


def _atomic_replace(source: Path, target: Path) -> None:
    with _REPLACE_LOCKS[hash(str(target.resolve())) % len(_REPLACE_LOCKS)]:
        for attempt in range(7):
            try:
                os.replace(source, target)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 6:
                    raise
                time.sleep(0.005 * 2**attempt)


@dataclass(frozen=True, slots=True)
class AttachmentStore:
    """채팅 첨부 파일의 안전한 저장소 (로컬 디스크 또는 Vercel Blob Private)."""

    root: Path
    blob: VercelBlobStorage | None = None

    def _active_blob(self) -> VercelBlobStorage | None:
        return self.blob if self.blob is not None else get_vercel_blob_storage()

    def _blob_key(self, storage_key: str) -> str:
        try:
            safe = validate_relative_blob_key(storage_key)
        except BlobStorageError as exc:
            raise AttachmentError(str(exc)) from exc
        return f"chat-attachments/{safe}"

    def storage_key(self, project_id: int, channel_id: int, attachment_id: int) -> str:
        return f"projects/{int(project_id)}/channels/{int(channel_id)}/{int(attachment_id)}.bin"

    def _resolve(self, storage_key: str) -> Path:
        root_resolved = self.root.resolve()
        target = (self.root / storage_key).resolve()
        if not target.is_relative_to(root_resolved) or target == root_resolved:
            raise AttachmentError(f"저장 루트 밖의 경로입니다: {storage_key}")
        return target

    def write(
        self, project_id: int, channel_id: int, attachment_id: int, data: bytes
    ) -> str:
        key = self.storage_key(project_id, channel_id, attachment_id)
        blob = self._active_blob()
        if blob is not None:
            try:
                blob.put_bytes(self._blob_key(key), data)
            except BlobStorageError as exc:
                import logging

                logging.getLogger(__name__).error(
                    "채팅 첨부 Blob 업로드 실패 key=%s err=%s", key, exc
                )
                raise AttachmentError(
                    "첨부 파일 저장소에 업로드하지 못했습니다. 잠시 후 다시 시도해 주세요."
                ) from exc
            return key
        target = self._resolve(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(f".part.{os.getpid()}.{uuid4().hex}")
        try:
            tmp.write_bytes(data)
            _atomic_replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return key

    def read(self, storage_key: str) -> bytes:
        blob = self._active_blob()
        if blob is not None:
            try:
                return blob.get_bytes(self._blob_key(storage_key))
            except BlobStorageError as exc:
                raise AttachmentError(str(exc)) from exc
        target = self._resolve(storage_key)
        if not target.is_file():
            raise FileNotFoundError(storage_key)
        return target.read_bytes()

    def remove(self, storage_key: str) -> tuple[bool, int, str | None]:
        blob = self._active_blob()
        if blob is not None:
            try:
                count, freed = blob.delete_prefix(self._blob_key(storage_key))
                return count > 0, freed, None
            except (AttachmentError, BlobStorageError) as exc:
                return False, 0, str(exc)
        try:
            target = self._resolve(storage_key)
            if not target.exists():
                return False, 0, None
            if target.is_dir():
                return False, 0, f"디렉터리는 첨부 파일이 아닙니다: {storage_key}"
            size = target.stat().st_size
            target.unlink()
            return True, size, None
        except (AttachmentError, OSError) as exc:
            return False, 0, str(exc)
