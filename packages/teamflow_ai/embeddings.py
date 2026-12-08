"""한국어·다국어 시맨틱 임베딩 엔진 (`BAAI/bge-m3` + 무GPU 경량 폴백).

사용처:
  1. 회의 비효율 탐지 (`repetition`, `topic_drift`) 시맨틱 유사도 고도화
  2. 크로스-미팅 시맨틱 검색 & 근거 Q&A (RAG)
  3. 채팅→업무 초안 생성 시 기존 칸반 업무 중복 경고
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import numpy as np

from teamflow_ai.model_registry import registry, release_cuda_memory

logger = logging.getLogger(__name__)

DEFAULT_EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "BAAI/bge-m3")
_TOKEN_RE = re.compile(r"[가-힣a-zA-Z0-9]+")
_EMBED_FAIL_UNTIL: float = 0.0
_VEC_CACHE_MAX = 4096
_VEC_CACHE_LOCK = threading.Lock()
_VEC_CACHE: OrderedDict[tuple[str, str], np.ndarray] = OrderedDict()


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _char_ngram_hash_vector(text: str, dim: int = 384) -> np.ndarray:
    """GPU·모델이 없는 테스트 환경에서도 한국어 부분일치·유의어 근사가 동작하는 결정적 벡터."""
    vec = np.zeros(dim, dtype=np.float32)
    cleaned = " ".join(_TOKEN_RE.findall(text.lower()))
    if not cleaned:
        return vec
    tokens = cleaned.split()
    features: list[str] = []
    for tok in tokens:
        features.append(f"w:{tok}")
        if len(tok) >= 2:
            for i in range(len(tok) - 1):
                features.append(f"b:{tok[i : i + 2]}")
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                features.append(f"t:{tok[i : i + 3]}")
    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest[:4], "little")
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        weight = 2.0 if feat.startswith("w:") else 1.0
        vec[h % dim] += sign * weight
    norm = float(np.linalg.norm(vec))
    if norm > 1e-9:
        vec /= norm
    return vec


class EmbeddingEngine:
    """SentenceTransformers (`BAAI/bge-m3`) 기반 시맨틱 임베딩기."""

    def __init__(
        self,
        *,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        use_fake: bool | None = None,
    ) -> None:
        self.model_name = model_name
        if use_fake is None:
            use_fake = os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {
                "1",
                "true",
                "yes",
            }
        self._use_fake = use_fake
        self._effective_engine = "ngram-hash" if use_fake else model_name

    @property
    def effective_engine(self) -> str:
        return self._effective_engine

    def _load_st_model(self) -> Any:
        import torch
        from sentence_transformers import SentenceTransformer

        device = "cuda" if torch.cuda.is_available() else "cpu"
        kwargs: dict[str, Any] = {}
        if device == "cuda":
            kwargs["model_kwargs"] = {"dtype": torch.float16}
        return SentenceTransformer(self.model_name, device=device, **kwargs)

    def embed(self, texts: list[str]) -> np.ndarray:
        """문장 목록을 L2-정규화 float32 행렬 `(N, D)` 로 변환한다(엔진+해시 LRU 캐시 적용)."""
        global _EMBED_FAIL_UNTIL
        if not texts:
            return np.zeros((0, 384), dtype=np.float32)

        if self._use_fake:
            self._effective_engine = "ngram-hash"
            return np.stack([_char_ngram_hash_vector(t) for t in texts], axis=0)

        if time.monotonic() < _EMBED_FAIL_UNTIL:
            self._effective_engine = "ngram-hash-fallback"
            return np.stack([_char_ngram_hash_vector(t) for t in texts], axis=0)

        keys = [(self.model_name, _text_hash(t)) for t in texts]
        cached_vecs: list[np.ndarray | None] = [None] * len(texts)
        missing_idx: list[int] = []
        with _VEC_CACHE_LOCK:
            for idx, key in enumerate(keys):
                hit = _VEC_CACHE.get(key)
                if hit is not None:
                    _VEC_CACHE.move_to_end(key)
                    cached_vecs[idx] = hit
                else:
                    missing_idx.append(idx)

        if not missing_idx:
            self._effective_engine = self.model_name
            return np.stack([v for v in cached_vecs if v is not None], axis=0)

        missing_texts = [texts[i] for i in missing_idx]
        try:
            with registry.acquire(
                "embeddings",
                model_name=self.model_name,
                tier="semantic",
                estimated_vram_mb=1200,
                idle_ttl_sec=600.0,
                loader=self._load_st_model,
                exclusive=True,
            ) as model:
                computed = np.asarray(
                    model.encode(
                        missing_texts,
                        normalize_embeddings=True,
                        convert_to_numpy=True,
                        show_progress_bar=False,
                    ),
                    dtype=np.float32,
                )
            with _VEC_CACHE_LOCK:
                for pos, orig_idx in enumerate(missing_idx):
                    vec = computed[pos]
                    cached_vecs[orig_idx] = vec
                    k = keys[orig_idx]
                    _VEC_CACHE[k] = vec
                    _VEC_CACHE.move_to_end(k)
                    while len(_VEC_CACHE) > _VEC_CACHE_MAX:
                        _VEC_CACHE.popitem(last=False)
            self._effective_engine = self.model_name
            return np.stack([v for v in cached_vecs if v is not None], axis=0)
        except Exception as exc:
            logger.warning("임베딩 모델(%s) 로드 실패, 경량 벡터로 폴백: %s", self.model_name, exc)
            _EMBED_FAIL_UNTIL = time.monotonic() + 30.0
            release_cuda_memory()
            self._effective_engine = "ngram-hash-fallback"
            return np.stack([_char_ngram_hash_vector(t) for t in texts], axis=0)


@dataclass(frozen=True, slots=True)
class SearchHit:
    index: int
    score: float
    text: str
    metadata: dict[str, Any]


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 1e-9 or nb <= 1e-9:
        return 0.0
    val = float(np.dot(a, b) / (na * nb))
    return max(-1.0, min(1.0, val if math.isfinite(val) else 0.0))


def semantic_search(
    query: str,
    items: list[tuple[str, dict[str, Any]]],
    *,
    engine: EmbeddingEngine | None = None,
    top_k: int = 5,
    min_score: float = 0.25,
) -> list[SearchHit]:
    """질의와 문서 목록 간 코사인 유사도 상위 항목을 반환한다."""
    if not query.strip() or not items:
        return []
    eng = engine or EmbeddingEngine()
    corpus = [text for text, _ in items]
    vecs = eng.embed([query, *corpus])
    q_vec = vecs[0]
    doc_vecs = vecs[1:]
    scores = doc_vecs @ q_vec
    ranked_idx = np.argsort(-scores)
    hits: list[SearchHit] = []
    for idx in ranked_idx[: max(1, top_k)]:
        score = float(scores[int(idx)])
        if not math.isfinite(score) or score < min_score:
            continue
        text, meta = items[int(idx)]
        hits.append(SearchHit(index=int(idx), score=round(score, 4), text=text, metadata=meta))
    return hits
