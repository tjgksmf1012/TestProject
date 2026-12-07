"""Vercel Blob Private Storage REST 어댑터.

Vercel Serverless / Fluid Compute 환경은 로컬 디스크(`/tmp` 외)가 비영속이므로
오디오 청크와 채팅 첨부 파일을 Private Blob 으로 저장·조회·삭제한다.

설계 원칙:
1. 모든 키는 상대 경로 검증(`validate_relative_blob_key`)을 거쳐 `..`·절대경로를 거부한다.
2. 모든 업로드는 `access=private` 로 올려 공개 URL 유출을 막고, 서버 권한 검사 뒤에만 내려준다.
3. `x-add-random-suffix: 0` 으로 결정적 키를 유지해 PUT 청크 재시도 멱등성을 지킨다.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from teamflow.config import Settings, get_settings

BLOB_API_VERSION = "13"
DEFAULT_BLOB_API_URL = "https://vercel.com/api/blob"
_LEGACY_BLOB_API_URL = "https://blob.vercel-storage.com"
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_DELETE_BATCH_SIZE = 100


def _extract_store_id(token: str) -> str:
    """`vercel_blob_rw_[store_]<storeId>_<secret>` 토큰에서 storeId 를 추출한다."""
    prefix = "vercel_blob_rw_"
    if token.startswith(prefix):
        rest = token[len(prefix) :]
        if rest.startswith("store_"):
            rest = rest[len("store_") :]
        parts = rest.split("_")
        return parts[0] if len(parts) >= 2 else ""
    parts = token.split("_")
    return parts[3] if len(parts) > 3 else ""


class BlobStorageError(RuntimeError):
    """객체 스토리지 설정 오류 또는 원격 요청 실패."""


@dataclass(frozen=True, slots=True)
class BlobObject:
    pathname: str
    url: str
    download_url: str
    size: int


def validate_relative_blob_key(key: str) -> str:
    """저장 루트 탈출(`..`, 선행 `/`, 빈 키)을 차단한 정규 POSIX 키를 돌려준다."""
    normalized = key.replace("\\", "/").strip()
    if not normalized or normalized.startswith("/") or "\x00" in normalized:
        raise BlobStorageError(f"유효하지 않은 스토리지 키입니다: {key}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise BlobStorageError(f"저장 루트 밖의 스토리지 키입니다: {key}")
    return str(PurePosixPath(*parts))


class VercelBlobStorage:
    """Vercel Blob HTTP API 클라이언트 (`httpx` 기반)."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = DEFAULT_BLOB_API_URL,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        cleaned = token.strip()
        if not cleaned:
            raise BlobStorageError(
                "STORAGE_BACKEND=vercel_blob 사용 시 BLOB_READ_WRITE_TOKEN 이 필요합니다"
            )
        self._token = cleaned
        self._store_id = _extract_store_id(cleaned)
        trimmed_url = base_url.rstrip("/")
        if trimmed_url == _LEGACY_BLOB_API_URL:
            trimmed_url = DEFAULT_BLOB_API_URL
        self._base_url = trimmed_url
        self._timeout = timeout
        self._transport = transport
        self._shared_client = httpx.Client(timeout=self._timeout, transport=self._transport)

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "x-api-version": BLOB_API_VERSION,
        }
        if self._store_id:
            headers["x-vercel-blob-store-id"] = self._store_id
        if extra:
            headers.update(extra)
        return headers

    def _request_with_retry(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                response = self._shared_client.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.25 * (2**attempt))
                    continue
                raise
            if response.status_code in _RETRYABLE_STATUS and attempt < 2:
                delay = 0.25 * (2**attempt)
                retry_after = (response.headers.get("retry-after") or "").strip()
                if retry_after:
                    with contextlib.suppress(ValueError):
                        delay = min(10.0, max(delay, float(retry_after)))
                time.sleep(delay)
                continue
            return response
        if last_exc is not None:
            raise last_exc
        raise BlobStorageError("Vercel Blob 요청에 실패했습니다")

    @staticmethod
    def _parse_json(response: httpx.Response, context: str) -> dict:
        try:
            data = response.json()
        except ValueError as exc:
            raise BlobStorageError(f"Vercel Blob {context} JSON 응답 오류") from exc
        if not isinstance(data, dict):
            raise BlobStorageError(f"Vercel Blob {context} 응답 형식이 올바르지 않습니다")
        return data

    def put_bytes(
        self,
        pathname: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        access: str = "private",
    ) -> BlobObject:
        safe_key = validate_relative_blob_key(pathname)
        url = f"{self._base_url}/"
        headers = self._headers(
            {
                "x-add-random-suffix": "0",
                "x-allow-overwrite": "1",
                "x-content-type": content_type,
                "x-vercel-blob-access": access,
                "x-cache-control-max-age": "0",
                "Content-Type": content_type,
            }
        )
        try:
            response = self._request_with_retry(
                "PUT",
                url,
                params={"pathname": safe_key},
                content=data,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise BlobStorageError(f"Vercel Blob 업로드 실패: {exc}") from exc
        if response.status_code >= 400:
            raise BlobStorageError(
                f"Vercel Blob 업로드 오류 ({response.status_code}): {response.text[:200]}"
            )
        payload = self._parse_json(response, "업로드")
        return BlobObject(
            pathname=str(payload.get("pathname") or safe_key),
            url=str(payload.get("url") or url),
            download_url=str(payload.get("downloadUrl") or payload.get("url") or url),
            size=len(data),
        )

    def list_blobs(self, prefix: str) -> list[BlobObject]:
        safe_prefix = validate_relative_blob_key(prefix)
        query_prefix = safe_prefix + ("/" if prefix.endswith("/") else "")
        items: list[BlobObject] = []
        cursor: str | None = None
        try:
            while True:
                params: dict[str, str | int] = {"prefix": query_prefix, "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                response = self._request_with_retry(
                    "GET",
                    self._base_url,
                    params=params,
                    headers=self._headers(),
                )
                if response.status_code >= 400:
                    raise BlobStorageError(
                        f"Vercel Blob 목록 조회 오류 ({response.status_code})"
                    )
                payload = self._parse_json(response, "목록 조회")
                for raw in payload.get("blobs", []):
                    items.append(
                        BlobObject(
                            pathname=str(raw["pathname"]),
                            url=str(raw["url"]),
                            download_url=str(raw.get("downloadUrl") or raw["url"]),
                            size=int(raw.get("size") or 0),
                        )
                    )
                if not payload.get("hasMore") or not payload.get("cursor"):
                    break
                cursor = str(payload["cursor"])
        except httpx.HTTPError as exc:
            raise BlobStorageError(f"Vercel Blob 목록 조회 실패: {exc}") from exc
        return items

    def get_bytes(self, pathname: str) -> bytes:
        safe_key = validate_relative_blob_key(pathname)
        if self._store_id:
            quoted = quote(safe_key, safe="/")
            target_url = f"https://{self._store_id}.private.blob.vercel-storage.com/{quoted}"
        else:
            matches = [b for b in self.list_blobs(safe_key) if b.pathname == safe_key]
            if not matches:
                raise FileNotFoundError(safe_key)
            target_url = matches[0].url
        try:
            response = self._request_with_retry(
                "GET",
                target_url,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Cache-Control": "no-store",
                },
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            raise BlobStorageError(f"Vercel Blob 다운로드 실패: {exc}") from exc
        if response.status_code == 404:
            raise FileNotFoundError(safe_key)
        if response.status_code >= 400:
            raise BlobStorageError(f"Vercel Blob 다운로드 오류 ({response.status_code})")
        return response.content

    def delete_urls(self, urls: list[str]) -> None:
        if not urls:
            return
        for start in range(0, len(urls), _DELETE_BATCH_SIZE):
            batch = urls[start : start + _DELETE_BATCH_SIZE]
            try:
                response = self._request_with_retry(
                    "POST",
                    f"{self._base_url}/delete",
                    json={"urls": batch},
                    headers=self._headers({"Content-Type": "application/json"}),
                )
            except httpx.HTTPError as exc:
                raise BlobStorageError(f"Vercel Blob 삭제 실패: {exc}") from exc
            if response.status_code >= 400:
                raise BlobStorageError(f"Vercel Blob 삭제 오류 ({response.status_code})")

    def delete_prefix(self, prefix: str) -> tuple[int, int]:
        """접두사·단일 키와 일치하는 Blob 을 삭제하고 `(건수, 해제 바이트)` 를 반환한다."""
        safe_prefix = validate_relative_blob_key(prefix)
        candidates = self.list_blobs(safe_prefix)
        exact_or_child = [
            b
            for b in candidates
            if b.pathname == safe_prefix or b.pathname.startswith(safe_prefix + "/")
        ]
        if not exact_or_child:
            return 0, 0
        self.delete_urls([b.url for b in exact_or_child])
        return len(exact_or_child), sum(b.size for b in exact_or_child)


_BLOB_CACHE: dict[tuple[str, str], VercelBlobStorage] = {}


def get_vercel_blob_storage(settings: Settings | None = None) -> VercelBlobStorage | None:
    """설정이 `vercel_blob` 일 때만 클라이언트를 돌려준다. 기본 `local` 에서는 None."""
    active = settings or get_settings()
    if active.storage_backend != "vercel_blob":
        return None
    key = ((active.blob_read_write_token or "").strip(), active.blob_api_base_url.rstrip("/"))
    cached = _BLOB_CACHE.get(key)
    if cached is not None:
        return cached
    created = VercelBlobStorage(token=key[0], base_url=key[1])
    _BLOB_CACHE[key] = created
    return created
