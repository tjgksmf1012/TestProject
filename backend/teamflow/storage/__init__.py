"""외부 객체 스토리지 추상화 (Vercel Blob Private 등).

채팅·오디오·유지보수 모듈이 공통으로 가져다 쓸 수 있도록
기여도·회의·채팅 도메인 모듈을 전혀 import 하지 않는 중립 계층으로 유지한다.
"""

from teamflow.storage.blob import (
    BlobObject,
    BlobStorageError,
    VercelBlobStorage,
    get_vercel_blob_storage,
    validate_relative_blob_key,
)

__all__ = [
    "BlobObject",
    "BlobStorageError",
    "VercelBlobStorage",
    "get_vercel_blob_storage",
    "validate_relative_blob_key",
]
