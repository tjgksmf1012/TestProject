"""다중 엔진 실시간·배치 AI 번역기 (RTX 4090 로컬 GPU).

지원 엔진:
  - `qwen`          : 이미 로컬 캐시된 `Qwen/Qwen2.5-3B-Instruct` (bf16 CUDA, 용어집 주입 가능)
  - `translategemma`: `google/translategemma-4b-it` (미설치/미인증 시 `qwen` 으로 투명 폴백)
  - `nllb`          : `facebook/nllb-200-distilled-600M` / `1.3B` (초저지연 Seq2Seq)
  - `fake`          : CI/테스트용 결정적 모의 번역기

공통 최적화:
  - 스레드 안전한 문장 단위 LRU 캐시 (실제 effective_engine 보존)
  - 프로젝트 전문용어집(Glossary) 정제·보존 지시 (프롬프트 인젝션 차단)
  - 복수 엔진 나란히 비교 (`compare_translation_engines`)
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from typing import Any

from teamflow_ai.model_registry import registry

logger = logging.getLogger(__name__)

SUPPORTED_LANGUAGES: dict[str, dict[str, str]] = {
    "ko": {"name": "한국어", "en_name": "Korean", "nllb": "kor_Hang"},
    "en": {"name": "English", "en_name": "English", "nllb": "eng_Latn"},
    "ja": {"name": "日本語", "en_name": "Japanese", "nllb": "jpn_Jpan"},
    "zh": {"name": "中文", "en_name": "Chinese (Simplified)", "nllb": "zho_Hans"},
    "es": {"name": "Español", "en_name": "Spanish", "nllb": "spa_Latn"},
    "fr": {"name": "Français", "en_name": "French", "nllb": "fra_Latn"},
    "de": {"name": "Deutsch", "en_name": "German", "nllb": "deu_Latn"},
    "vi": {"name": "Tiếng Việt", "en_name": "Vietnamese", "nllb": "vie_Latn"},
}

ALLOWED_TRANSLATION_ENGINES = frozenset({"qwen", "translategemma", "nllb", "fake"})

# 한→일 소프트웨어 협업 용어 기본 힌트(배포 -> 配布 오역 방지)
_DEFAULT_IT_GLOSSARY_JA: dict[str, str] = {
    "칸반 보드": "カンバンボード",
    "배포": "デプロイ",
    "칸반": "カンバン",
    "스프린트": "スプリント",
}

_BRAND_MANGLE_RE: dict[str, re.Pattern[str]] = {
    "teamflow": re.compile(
        r"(?:チームフロー|ティムフロー|Timflow|Team\s*Flow|팀플로우)", re.IGNORECASE
    ),
}

DEFAULT_TRANSLATION_ENGINE = os.environ.get("LIVE_TRANSLATION_ENGINE", "qwen")
DEFAULT_QWEN_MODEL = os.environ.get("TEAMFLOW_TRANSLATE_QWEN_MODEL", "Qwen/Qwen2.5-3B-Instruct")
DEFAULT_TGEMMA_MODEL = os.environ.get(
    "TEAMFLOW_TRANSLATEGEMMA_MODEL", "google/translategemma-4b-it"
)
DEFAULT_NLLB_MODEL = os.environ.get("TEAMFLOW_NLLB_MODEL", "facebook/nllb-200-distilled-600M")

_CACHE_MAX = 1024
_CACHE_LOCK = threading.Lock()
# value = (translated_text, effective_engine, fallback_note)
_CacheKey = tuple[bool, str, str, str, str, str]
_CacheVal = tuple[str, str, str | None]
_CACHE: OrderedDict[_CacheKey, _CacheVal] = OrderedDict()
_CTRL_WS_RE = re.compile(r"[\r\n\t\x00-\x1f]+")


def _is_fake_mode(engine: str | None = None) -> bool:
    if engine == "fake":
        return True
    return os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {"1", "true", "yes"}


def _sanitize_lang(lang: str | None, *, default: str) -> str:
    cleaned = (lang or default).strip().lower() or default
    if cleaned not in SUPPORTED_LANGUAGES:
        raise ValueError(f"지원하지 않는 언어 코드입니다: {lang}")
    return cleaned


def _sanitize_glossary(glossary: dict[str, str] | None) -> list[tuple[str, str]]:
    """용어집을 정렬·정제해 프롬프트 인젝션 및 캐시 키 불일치를 방지한다."""
    if not glossary:
        return []
    cleaned: list[tuple[str, str]] = []
    for k, v in sorted(glossary.items()):
        ck = _CTRL_WS_RE.sub(" ", str(k)).strip()[:80]
        cv = _CTRL_WS_RE.sub(" ", str(v)).strip()[:80]
        if ck and cv:
            cleaned.append((ck, cv))
        if len(cleaned) >= 20:
            break
    return cleaned


def _load_causal_lm(model_id: str) -> tuple[Any, Any]:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_id)
    dtype = torch.bfloat16 if torch.cuda.is_available() else torch.float32
    model = AutoModelForCausalLM.from_pretrained(
        model_id,
        dtype=dtype,
        device_map="auto" if torch.cuda.is_available() else None,
    )
    model.eval()
    return tokenizer, model


def acquire_qwen_lm(model_id: str = DEFAULT_QWEN_MODEL):
    """번역·회의 분석·Q&A 가 단일 슬롯(`llm_qwen`)과 티어를 공유하도록 통일된 대여 헬퍼."""
    return registry.acquire(
        "llm_qwen",
        model_name=model_id,
        tier="realtime",
        estimated_vram_mb=6200,
        idle_ttl_sec=600.0,
        loader=lambda: _load_causal_lm(model_id),
        exclusive=True,
    )


def _load_nllb(model_id: str) -> tuple[Any, Any]:
    import torch
    from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_id)
    dtype = torch.float16 if torch.cuda.is_available() else torch.float32
    model = AutoModelForSeq2SeqLM.from_pretrained(model_id, dtype=dtype)
    if torch.cuda.is_available():
        model = model.to("cuda")
    model.eval()
    return tokenizer, model


def _translate_with_causal_lm(
    *,
    slot_key: str,
    model_id: str,
    estimated_vram_mb: int,
    text: str,
    source_lang: str,
    target_lang: str,
    glossary_pairs: list[tuple[str, str]],
) -> str:
    import torch

    ctx = (
        acquire_qwen_lm(model_id)
        if slot_key == "llm_qwen"
        else registry.acquire(
            slot_key,
            model_name=model_id,
            tier="realtime",
            estimated_vram_mb=estimated_vram_mb,
            idle_ttl_sec=600.0,
            loader=lambda: _load_causal_lm(model_id),
            exclusive=True,
        )
    )
    src_name = SUPPORTED_LANGUAGES[source_lang]["en_name"]
    tgt_name = SUPPORTED_LANGUAGES[target_lang]["en_name"]

    effective_pairs = list(glossary_pairs)
    if source_lang == "ko" and target_lang == "ja":
        existing_keys = {k for k, _ in effective_pairs}
        for k, v in _DEFAULT_IT_GLOSSARY_JA.items():
            if k in text and k not in existing_keys and len(effective_pairs) < 20:
                effective_pairs.append((k, v))

    # 긴 원문 용어('칸반 보드')가 먼저 매칭되면 부분 문자열('칸반')과 충돌하지 않도록 정리
    matched_sorted = sorted(
        [(k, v) for k, v in effective_pairs[:20] if k in text],
        key=lambda kv: len(kv[0]),
        reverse=True,
    )
    active_pairs: list[tuple[str, str]] = []
    for k, v in matched_sorted:
        if any(k != prev_k and k in prev_k for prev_k, _ in active_pairs):
            continue
        active_pairs.append((k, v))
    glossary_hint = ""
    if active_pairs:
        pairs = ", ".join(f'"{k}" -> "{v}"' for k, v in active_pairs)
        glossary_hint = (
            " MANDATORY glossary: every source term below appears in the input and MUST "
            f"appear verbatim using its exact target spelling in your output: {pairs}."
        )
    elif effective_pairs:
        pairs = ", ".join(f'"{k}" -> "{v}"' for k, v in effective_pairs[:20])
        glossary_hint = f" Preserve these exact glossary terms when present: {pairs}."

    ko_guard = (
        " Translate weekdays literally (Monday=월요일, Tuesday=화요일, Wednesday=수요일, "
        "Thursday=목요일, Friday=금요일, Saturday=토요일, Sunday=일요일), "
        "and write natural pure Korean without mixed English-Korean words or Chinese characters."
        if target_lang == "ko"
        else ""
    )
    system_msg = (
        f"You are a real-time meeting subtitle translator. "
        f"Translate accurately and naturally from {src_name} into {tgt_name}. "
        f"Output ONLY the translated text with no explanation, quotes, or extra commentary."
        f"{ko_guard}"
        f"{glossary_hint}"
    )

    def _run_gen(tokenizer: Any, model: Any, msgs: list[dict[str, str]]) -> str:
        prompt = tokenizer.apply_chat_template(
            msgs, tokenize=False, add_generation_prompt=True
        )
        inputs = tokenizer(prompt, return_tensors="pt")
        if torch.cuda.is_available():
            inputs = {k: v.to(model.device) for k, v in inputs.items()}
        input_len = inputs["input_ids"].shape[-1]
        max_new = min(256, max(48, len(text) * 2))
        with torch.inference_mode():
            out = model.generate(
                **inputs,
                max_new_tokens=max_new,
                do_sample=False,
                pad_token_id=tokenizer.eos_token_id,
            )
        decoded = tokenizer.decode(out[0][input_len:], skip_special_tokens=True).strip()
        stripped = decoded.strip().strip('"').strip("'")
        cleaned_lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        return cleaned_lines[0] if cleaned_lines else ""

    def _apply_brand_guard(out_text: str) -> str:
        fixed = out_text
        for _, target_term in active_pairs:
            pat = _BRAND_MANGLE_RE.get(target_term.lower())
            if pat and target_term.lower() not in fixed.lower():
                fixed = pat.sub(target_term, fixed)
        return fixed

    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": text},
    ]
    with ctx as pair:
        tokenizer, model = pair
        first_out = _apply_brand_guard(_run_gen(tokenizer, model, messages))
        # P2-03 & D-04: 소형 3B 모델이 필수 용어집 단어(팀플로우→TeamFlow)를 누락한 경우 1회 보정
        missing = [
            (k, v)
            for k, v in active_pairs
            if v.lower() not in first_out.lower()
        ]
        if missing and first_out:
            missing_desc = ", ".join(f'"{k}" -> "{v}"' for k, v in missing)
            retry_msgs = [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": text},
                {"role": "assistant", "content": first_out},
                {
                    "role": "user",
                    "content": (
                        f"Your translation omitted required glossary term(s): {missing_desc}. "
                        f"Rewrite the {tgt_name} translation so every required term appears "
                        "verbatim. Output ONLY the corrected translation."
                    ),
                },
            ]
            retried = _apply_brand_guard(_run_gen(tokenizer, model, retry_msgs))
            if retried:
                retried_missing = [
                    (k, v) for k, v in active_pairs if v.lower() not in retried.lower()
                ]
                if len(retried_missing) < len(missing):
                    return retried
        return first_out


def _translate_with_nllb(
    *,
    model_id: str,
    text: str,
    source_lang: str,
    target_lang: str,
) -> str:
    import torch

    src_code = SUPPORTED_LANGUAGES[source_lang]["nllb"]
    tgt_code = SUPPORTED_LANGUAGES[target_lang]["nllb"]
    # exclusive=True 로 tokenizer.src_lang 멀티스레드 레이스 완전 차단
    with registry.acquire(
        "translator_nllb",
        model_name=model_id,
        tier="realtime",
        estimated_vram_mb=1500,
        idle_ttl_sec=600.0,
        loader=lambda: _load_nllb(model_id),
        exclusive=True,
    ) as pair:
        tokenizer, model = pair
        tokenizer.src_lang = src_code
        inputs = tokenizer(text, return_tensors="pt", truncation=True, max_length=512)
        if torch.cuda.is_available():
            inputs = {k: v.to(model.device) for k, v in inputs.items()}
        forced_bos = tokenizer.convert_tokens_to_ids(tgt_code)
        with torch.inference_mode():
            out = model.generate(
                **inputs,
                forced_bos_token_id=forced_bos,
                max_new_tokens=256,
                num_beams=2,
            )
        return str(tokenizer.batch_decode(out, skip_special_tokens=True)[0]).strip()


@dataclass(frozen=True, slots=True)
class TranslationResult:
    source_text: str
    translated_text: str
    source_lang: str
    target_lang: str
    requested_engine: str
    effective_engine: str
    latency_ms: int
    cached: bool = False
    fallback_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def translate_text(
    text: str,
    *,
    source_lang: str = "ko",
    target_lang: str = "en",
    engine: str | None = None,
    glossary: dict[str, str] | None = None,
) -> TranslationResult:
    """단일 문장을 실시간/배치 번역한다."""
    cleaned = text.strip()
    req_engine = (engine or DEFAULT_TRANSLATION_ENGINE).strip().lower()
    if req_engine not in ALLOWED_TRANSLATION_ENGINES:
        req_engine = "qwen"
    src = _sanitize_lang(source_lang, default="ko")
    tgt = _sanitize_lang(target_lang, default="en")

    if not cleaned or src == tgt:
        return TranslationResult(
            source_text=cleaned,
            translated_text=cleaned,
            source_lang=src,
            target_lang=tgt,
            requested_engine=req_engine,
            effective_engine="passthrough",
            latency_ms=0,
            cached=True,
        )

    glossary_pairs = _sanitize_glossary(glossary)
    glossary_sig = "|".join(f"{k}={v}" for k, v in glossary_pairs)
    fake_mode = _is_fake_mode(req_engine)
    cache_key = (fake_mode, req_engine, src, tgt, glossary_sig, cleaned)
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit is not None:
            _CACHE.move_to_end(cache_key)
            cached_text, cached_effective, cached_note = hit
            return TranslationResult(
                source_text=cleaned,
                translated_text=cached_text,
                source_lang=src,
                target_lang=tgt,
                requested_engine=req_engine,
                effective_engine=cached_effective,
                latency_ms=0,
                cached=True,
                fallback_note=cached_note,
            )

    t0 = time.perf_counter()
    if fake_mode:
        prefix = SUPPORTED_LANGUAGES[tgt]["en_name"]
        translated = f"[{prefix}] {cleaned}"
        for k, v in glossary_pairs:
            translated = translated.replace(k, v)
        ms = max(5, int((time.perf_counter() - t0) * 1000))
        _store_cache(cache_key, (translated, "fake", None))
        return TranslationResult(
            source_text=cleaned,
            translated_text=translated,
            source_lang=src,
            target_lang=tgt,
            requested_engine=req_engine,
            effective_engine="fake",
            latency_ms=ms,
        )

    fallback_note: str | None = None
    effective = req_engine
    translated = ""

    if req_engine == "translategemma":
        try:
            translated = _translate_with_causal_lm(
                slot_key="translator_tgemma",
                model_id=DEFAULT_TGEMMA_MODEL,
                estimated_vram_mb=8200,
                text=cleaned,
                source_lang=src,
                target_lang=tgt,
                glossary_pairs=glossary_pairs,
            )
            effective = DEFAULT_TGEMMA_MODEL
        except Exception as exc:
            logger.warning("TranslateGemma 로드/실행 실패, 로컬 Qwen2.5 로 폴백: %s", exc)
            fallback_note = f"TranslateGemma 미가용으로 로컬 {DEFAULT_QWEN_MODEL} 폴백"
            translated = _translate_with_causal_lm(
                slot_key="llm_qwen",
                model_id=DEFAULT_QWEN_MODEL,
                estimated_vram_mb=6200,
                text=cleaned,
                source_lang=src,
                target_lang=tgt,
                glossary_pairs=glossary_pairs,
            )
            effective = DEFAULT_QWEN_MODEL
    elif req_engine == "nllb":
        try:
            translated = _translate_with_nllb(
                model_id=DEFAULT_NLLB_MODEL,
                text=cleaned,
                source_lang=src,
                target_lang=tgt,
            )
            effective = DEFAULT_NLLB_MODEL
        except Exception as exc:
            logger.warning("NLLB 로드/실행 실패, 로컬 Qwen2.5 로 폴백: %s", exc)
            fallback_note = f"NLLB 미가용으로 로컬 {DEFAULT_QWEN_MODEL} 폴백"
            translated = _translate_with_causal_lm(
                slot_key="llm_qwen",
                model_id=DEFAULT_QWEN_MODEL,
                estimated_vram_mb=6200,
                text=cleaned,
                source_lang=src,
                target_lang=tgt,
                glossary_pairs=glossary_pairs,
            )
            effective = DEFAULT_QWEN_MODEL
    else:
        translated = _translate_with_causal_lm(
            slot_key="llm_qwen",
            model_id=DEFAULT_QWEN_MODEL,
            estimated_vram_mb=6200,
            text=cleaned,
            source_lang=src,
            target_lang=tgt,
            glossary_pairs=glossary_pairs,
        )
        effective = DEFAULT_QWEN_MODEL

    ms = int((time.perf_counter() - t0) * 1000)
    if translated:
        _store_cache(cache_key, (translated, effective, fallback_note))
    return TranslationResult(
        source_text=cleaned,
        translated_text=translated or cleaned,
        source_lang=src,
        target_lang=tgt,
        requested_engine=req_engine,
        effective_engine=effective,
        latency_ms=ms,
        fallback_note=fallback_note,
    )


def _store_cache(
    key: tuple[bool, str, str, str, str, str],
    value: tuple[str, str, str | None],
) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = value
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


def compare_translation_engines(
    text: str,
    *,
    source_lang: str = "ko",
    target_lang: str = "en",
    engines: list[str] | None = None,
    glossary: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """여러 번역 엔진 결과를 지연시간(ms)과 함께 나란히 비교한다."""
    targets = (engines or ["qwen", "nllb"])[:4]
    return [
        translate_text(
            text,
            source_lang=source_lang,
            target_lang=target_lang,
            engine=eng,
            glossary=glossary,
        ).to_dict()
        for eng in targets
    ]
