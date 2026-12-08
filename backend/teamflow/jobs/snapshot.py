"""로컬 SQLite, 오디오, 채팅 첨부를 함께 백업하고 새 위치로 복원합니다.

오디오·첨부와 DB의 같은 시점을 보장하려면 쓰는 서버/워커를 멈춘 뒤 호출합니다.
설정·인증 정보는 수집하지 않으며 기존 복원 대상은 덮어쓰지 않습니다.
실패 시 부분 생성된 임시 폴더/파일을 자동으로 정리합니다 (QA-P1-18).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import uuid4

_EXCLUDED_FILENAMES = frozenset({".teamflow-worker.lock", ".teamflow-worker.heartbeat"})
_DISK_MARGIN_BYTES = 16 * 1024 * 1024  # 16MB 여유 마진


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _files(root: Path) -> list[Path]:
    result = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("백업에 심볼릭 링크를 포함할 수 없습니다")
        if path.is_file() and path.name not in _EXCLUDED_FILENAMES:
            result.append(path)
    return sorted(result)


def _check_disk_space(target_parent: Path, required_bytes: int) -> None:
    """대상 볼륨 여유 공간이 백업/복원 크기 + 마진보다 충분한지 사전 검증한다."""
    probe = target_parent
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    free_bytes = shutil.disk_usage(probe).free
    needed = int(required_bytes * 1.15) + _DISK_MARGIN_BYTES
    if free_bytes < needed:
        raise ValueError(
            f"디스크 여유 공간이 부족합니다 (필요 약 {needed // (1024 * 1024)}MB, "
            f"가용 {free_bytes // (1024 * 1024)}MB)"
        )


def create_snapshot(
    database: Path,
    audio_root: Path,
    destination: Path,
    *,
    attachments_root: Path | None = None,
) -> dict:
    database, audio_root, destination = (
        path.resolve() for path in (database, audio_root, destination)
    )
    resolved_att = attachments_root.resolve() if attachments_root is not None else None
    if not database.is_file() or not audio_root.is_dir():
        raise ValueError("백업할 DB 파일과 오디오 폴더가 필요합니다")
    if resolved_att is not None and not resolved_att.is_dir():
        raise ValueError("백업할 채팅 첨부 폴더가 존재하지 않습니다")
    if destination.exists() or destination.is_relative_to(audio_root):
        raise ValueError("백업 위치는 원본 오디오 밖의 새 폴더여야 합니다")
    if resolved_att is not None and destination.is_relative_to(resolved_att):
        raise ValueError("백업 위치는 원본 채팅 첨부 폴더 밖이어야 합니다")

    audio_files = _files(audio_root)
    att_files = _files(resolved_att) if resolved_att is not None else []
    total_bytes = (
        database.stat().st_size
        + sum(p.stat().st_size for p in audio_files)
        + sum(p.stat().st_size for p in att_files)
    )
    _check_disk_space(destination.parent, total_bytes)

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}.tmp-{uuid4().hex[:8]}"
    try:
        staging.mkdir(parents=True)
        (staging / "audio").mkdir()
        if resolved_att is not None:
            (staging / "attachments").mkdir()
        with (
            closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(staging / "database.sqlite3")) as target,
        ):
            source.backup(target)
        for path in audio_files:
            target = staging / "audio" / path.relative_to(audio_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        if resolved_att is not None:
            for path in att_files:
                target = staging / "attachments" / path.relative_to(resolved_att)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
        version = 2 if resolved_att is not None else 1
        manifest = {
            "version": version,
            "created_at": datetime.now(UTC).isoformat(),
            "includes_attachments": resolved_att is not None,
            "files": {
                path.relative_to(staging).as_posix(): _digest(path) for path in _files(staging)
            },
        }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        verify_snapshot(staging)
        staging.rename(destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {
        "version": version,
        "files": len(manifest["files"]),
        "attachments": len(att_files),
        "verified": True,
    }


def verify_snapshot(snapshot: Path) -> dict:
    snapshot = snapshot.resolve()
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    version = manifest.get("version")
    if version not in {1, 2} or "database.sqlite3" not in manifest.get("files", {}):
        raise ValueError("지원하지 않는 백업 형식입니다")
    allowed_prefixes = ("audio/", "attachments/") if version == 2 else ("audio/",)
    for name, digest in manifest["files"].items():
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or "\\" in name:
            raise ValueError("백업 파일 경로가 올바르지 않습니다")
        if name != "database.sqlite3" and not name.startswith(allowed_prefixes):
            raise ValueError("백업에 허용되지 않은 경로가 있습니다")
        path = snapshot / name
        if not path.resolve().is_relative_to(snapshot) or path.is_symlink():
            raise ValueError("백업 밖의 파일을 참조하고 있습니다")
        if not path.is_file() or _digest(path) != digest:
            raise ValueError(f"백업 무결성 검사 실패: {name}")
    actual = {p.relative_to(snapshot).as_posix() for p in _files(snapshot)}
    if actual != set(manifest["files"]) | {"manifest.json"}:
        raise ValueError("백업 파일 목록이 일치하지 않습니다")
    with closing(
        sqlite3.connect((snapshot / "database.sqlite3").as_uri() + "?mode=ro", uri=True)
    ) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("백업 DB 검사에 실패했습니다")
    return manifest


def restore_snapshot(
    snapshot: Path,
    database: Path,
    audio_root: Path,
    *,
    attachments_root: Path | None = None,
) -> dict:
    manifest = verify_snapshot(snapshot)
    database, audio_root = database.resolve(), audio_root.resolve()
    has_attachments = any(name.startswith("attachments/") for name in manifest["files"])
    resolved_att = (
        attachments_root.resolve()
        if attachments_root is not None
        else (audio_root.parent / "chat_attachments" if has_attachments else None)
    )
    if database.exists() or audio_root.exists() or database.is_relative_to(audio_root):
        raise ValueError("복원 대상 DB와 오디오 폴더는 모두 새 위치여야 합니다")
    if resolved_att is not None and (
        resolved_att.exists() or database.is_relative_to(resolved_att)
    ):
        raise ValueError("복원 대상 채팅 첨부 폴더는 새 위치여야 합니다")

    total_bytes = sum((snapshot / name).stat().st_size for name in manifest["files"])
    _check_disk_space(database.parent, total_bytes)

    created_db = False
    created_audio = False
    created_att = False
    try:
        database.parent.mkdir(parents=True, exist_ok=True)
        audio_root.mkdir(parents=True)
        created_audio = True
        if resolved_att is not None:
            resolved_att.mkdir(parents=True)
            created_att = True
        with database.open("xb") as target, (snapshot / "database.sqlite3").open("rb") as source:
            created_db = True
            shutil.copyfileobj(source, target)
        restored_att = 0
        for name in manifest["files"]:
            if name.startswith("audio/"):
                target = audio_root / PurePosixPath(name).relative_to("audio")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(snapshot / name, target)
            elif name.startswith("attachments/") and resolved_att is not None:
                target = resolved_att / PurePosixPath(name).relative_to("attachments")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(snapshot / name, target)
                restored_att += 1
    except Exception:
        if created_db:
            database.unlink(missing_ok=True)
        if created_audio:
            shutil.rmtree(audio_root, ignore_errors=True)
        if created_att and resolved_att is not None:
            shutil.rmtree(resolved_att, ignore_errors=True)
        raise
    return {
        "files": len(manifest["files"]),
        "attachments": restored_att,
        "restored": True,
    }
