"""다중 엔진 실시간·배치 AI 번역기 (RTX 4090 로컬 GPU).

지원 엔진:
  - `qwen`          : 이미 로컬 캐시된 `Qwen/Qwen2.5-3B-Instruct` (bf16 CUDA, 용어집 주입 가능)
  - `translategemma`: `google/translategemma-4b-it` (미설치/미인증 시 `qwen` 으로 투명 폴백)
  - `nllb`          : `facebook/nllb-200-distilled-600M` / `1.3B` (초저지연 Seq2Seq)
  - `fake`          : CI/테스트용 결정적 모의 번역기

공통 최적화:
  - 문장 단위 LRU 캐시 (동일 문장 재요청 시 0ms 반환)
  - 프로젝트 전문용어집(Glossary) 보존 지시 (예: TeamFlow, 칸반, WebRTC, PR)
  - 복수 엔진 나란히 비교 (`compare_translation_engines`)
"""

from __future__ import annotations

import logging
import os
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

DEFAULT_TRANSLATION_ENGINE = os.environ.get("LIVE_TRANSLATION_ENGINE", "qwen")
DEFAULT_QWEN_MODEL = os.environ.get("TEAMFLOW_TRANSLATE_QWEN_MODEL", "Qwen/Qwen2.5-3B-Instruct")
DEFAULT_TGEMMA_MODEL = os.environ.get(
    "TEAMFLOW_TRANSLATEGEMMA_MODEL", "google/translategemma-4b-it"
)
DEFAULT_NLLB_MODEL = os.environ.get("TEAMFLOW_NLLB_MODEL", "facebook/nllb-200-distilled-600M")

_CACHE_MAX = 1024
_CACHE: OrderedDict[tuple[str, str, str, str, str], str] = OrderedDict()


def _is_fake_mode(engine: str | None = None) -> bool:
    if engine == "fake":
        return True
    return os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {"1", "true", "yes"}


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
    glossary: dict[str, str] | None,
) -> str:
    import torch

    tokenizer, model = registry.get_or_load(
        slot_key,
        model_name=model_id,
        tier="realtime",
        estimated_vram_mb=estimated_vram_mb,
        idle_ttl_sec=600.0,
        loader=lambda: _load_causal_lm(model_id),
    )
    src_name = SUPPORTED_LANGUAGES.get(source_lang, {}).get("en_name", source_lang)
    tgt_name = SUPPORTED_LANGUAGES.get(target_lang, {}).get("en_name", target_lang)

    glossary_hint = ""
    if glossary:
        pairs = ", ".join(f"{k} -> {v}" for k, v in list(glossary.items())[:20])
        glossary_hint = f" Preserve these exact glossary terms: {pairs}."

    system_msg = (
        f"You are a real-time meeting subtitle translator. "
        f"Translate accurately and naturally from {src_name} into {tgt_name}. "
        f"Output ONLY the translated text with no explanation, quotes, or extra commentary."
        f"{glossary_hint}"
    )
    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": text},
    ]
    prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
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
    # 따옴표·앞뒤 개행 정리
    return decoded.strip().strip('"').strip("'").splitlines()[0].strip() if decoded else ""


def _translate_with_nllb(
    *,
    model_id: str,
    text: str,
    source_lang: str,
    target_lang: str,
) -> str:
    import torch

    tokenizer, model = registry.get_or_load(
        "translator_nllb",
        model_name=model_id,
        tier="realtime",
        estimated_vram_mb=1500,
        idle_ttl_sec=600.0,
        loader=lambda: _load_nllb(model_id),
    )
    src_code = SUPPORTED_LANGUAGES.get(source_lang, {}).get("nllb", "kor_Hang")
    tgt_code = SUPPORTED_LANGUAGES.get(target_lang, {}).get("nllb", "eng_Latn")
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
    src = source_lang.strip().lower() or "ko"
    tgt = target_lang.strip().lower() or "en"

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

    glossary_sig = (
        "|".join(f"{k}={v}" for k, v in sorted(glossary.items())) if glossary else ""
    )
    cache_key = (req_engine, src, tgt, glossary_sig, cleaned)
    if cache_key in _CACHE:
        _CACHE.move_to_end(cache_key)
        return TranslationResult(
            source_text=cleaned,
            translated_text=_CACHE[cache_key],
            source_lang=src,
            target_lang=tgt,
            requested_engine=req_engine,
            effective_engine=req_engine,
            latency_ms=0,
            cached=True,
        )

    t0 = time.perf_counter()
    if _is_fake_mode(req_engine):
        prefix = SUPPORTED_LANGUAGES.get(tgt, {}).get("en_name", tgt.upper())
        translated = f"[{prefix}] {cleaned}"
        if glossary:
            for k, v in glossary.items():
                translated = translated.replace(k, v)
        ms = max(5, int((time.perf_counter() - t0) * 1000))
        _store_cache(cache_key, translated)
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
                glossary=glossary,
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
                glossary=glossary,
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
                glossary=glossary,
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
            glossary=glossary,
        )
        effective = DEFAULT_QWEN_MODEL

    ms = int((time.perf_counter() - t0) * 1000)
    if translated:
        _store_cache(cache_key, translated)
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


def _store_cache(key: tuple[str, str, str, str, str], value: str) -> None:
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
    targets = engines or ["qwen", "nllb"]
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
