"""실용 AI 확장 모듈 5종 (기여도 4대 불변식 및 법적 가드레일 100% 준수).

포함 기능:
  1. 한국어 13종 발화유형 분류기 (`classify_utterances`) — `vocab.UtteranceType` 단일 어휘 SSOT
  2. 회의 비효율 시맨틱 탐지기 (`analyze_inefficiencies`) — 관찰 지표(`severity="info"`) 전용
  3. 회의 종합 분석·업무 추출·하이라이트 (`analyze_meeting`) — 근거 발화 ID 강제 연결
  4. 크로스-미팅 시맨틱 검색 & 근거 Q&A (`answer_with_citations`) — 환각 차단·근거 검증
  5. 회의 전 30초 브리핑 (`build_pre_meeting_brief`) & 채팅→업무 초안 (`draft_task_from_chat`)

⛔ 절대 원칙:
  - 사람에 대한 순위, 단일 점수, 특정 개인 실명 비난, 태도/감정 평가는 생성하지 않는다.
  - 업무는 초안·후보만 제안하며 사람이 확인·승인해야 등록된다.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from teamflow_ai.embeddings import EmbeddingEngine, cosine_similarity, semantic_search
from teamflow_ai.model_registry import registry
from teamflow_ai.translator import acquire_qwen_lm

logger = logging.getLogger(__name__)

# 한국어 13종 발화유형 — backend/teamflow/db/vocab.py:UtteranceType 단일 어휘
UTTERANCE_LABELS: dict[str, str] = {
    "question": "질문",
    "proposal": "제안",
    "answer": "정보 제공",
    "agreement": "동의",
    "objection": "반대 의견",
    "refinement": "보완 의견",
    "decision": "결정",
    "request": "업무 요청",
    "commitment": "일정 약속",
    "confirmation": "확인 요청",
    "opinion": "의견",
    "social": "맞장구",
    "other": "기타",
}

# LLM 이 간혹 구형/대문자 별칭을 출력할 때 SSOT 13종으로 정규화하는 표
_LABEL_ALIASES: dict[str, str] = {
    "question": "question",
    "proposal": "proposal",
    "answer": "answer",
    "info_share": "answer",
    "agreement": "agreement",
    "objection": "objection",
    "disagreement": "objection",
    "risk": "objection",
    "refinement": "refinement",
    "summary": "refinement",
    "decision": "decision",
    "request": "request",
    "task_assign": "request",
    "commitment": "commitment",
    "schedule": "commitment",
    "confirmation": "confirmation",
    "clarification": "confirmation",
    "opinion": "opinion",
    "social": "social",
    "chitchat": "social",
    "other": "other",
}

# 순서 = 우선순위 (게이밍 방지: 짧은 추임새 '좋아요'/'네 맞아요'는 0점 social 우선)
_SOCIAL_SHORT_RE = re.compile(
    r"^(?:네|예|응|어|아|오|음|좋아요|좋습니다|맞아요|그러네요|그렇군요|알겠습니다|"
    r"감사합니다|고맙습니다|수고하셨습니다|안녕하세요|반갑습니다)[\s,.!?~]*$"
)

_RULE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    (
        "decision",
        (
            "결정",
            "확정",
            "하기로",
            "결론",
            "채택",
            "로 하죠",
            "로 갑시다",
            "decided to",
            "we decided",
            "agreed to",
        ),
    ),
    (
        "commitment",
        (
            "맡을게",
            "맡겠",
            "구현하겠",
            "작성하겠",
            "진행하겠",
            "하겠습니다",
            "할게요",
            "올려둘게",
            "준비할게",
            "정리할게",
            "보내드릴게",
            "만들어둘게",
            "제출할게",
            "i will ",
            "i'll ",
        ),
    ),
    (
        "request",
        ("부탁드", "부탁해", "해 주세요", "해주세요", "맡아 주", "담당해", "could you", "please "),
    ),
    (
        "objection",
        ("반대", "글쎄", "어렵", "좀 아닌", "다르게 생각", "문제가 있", "우려", "리스크", "위험"),
    ),
    ("refinement", ("보완", "추가로", "대신에", "정리하면", "요약하면", "조금 더")),
    (
        "confirmation",
        ("무슨 뜻", "다시 설명", "정확히", "확인 차", "말씀이신가요", "맞나요", "맞죠"),
    ),
    ("proposal", ("제안", "어떨까", "어때요", "해보면", "도입하", "바꾸는 게", "할까요")),
    ("question", ("?", "어떻게", "왜 ", "언제", "누가", "인지요", "인가요")),
    (
        "agreement",
        (
            "동의합니다",
            "찬성합니다",
            "찬성",
            "동의해요",
            "그렇게 하시죠",
            "sounds great",
            "i agree",
        ),
    ),
    (
        "answer",
        ("공유", "참고로", "알려드리", "확인해보니", "현재 상태", "완료됐", "때문입니다", "이유는"),
    ),
    ("opinion", ("생각에는", "것 같아", "같습니다", "느낌이", "개인적으로")),
]

_DEFAULT_LLM_MODEL = os.environ.get("TEAMFLOW_LLM_MODEL", "Qwen/Qwen2.5-3B-Instruct")
_CONTENT_TOKEN_RE = re.compile(r"[가-힣a-zA-Z0-9]{2,}")
_CITATION_REF_RE = re.compile(r"\[#(\d+)\]")
_REFUSAL_CUES = (
    "근거를 찾지 못",
    "관련 내용을 찾지 못",
    "관련 회의 근거가 없",
    "제공된 발화에 없",
    "확인할 수 없",
    "알 수 없습니다",
    "언급되지 않았",
)


def _safe_uid(u: dict[str, Any], index: int) -> int:
    raw = u.get("id")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return index + 1


def _normalize_label(raw: str | None) -> str:
    if not raw:
        return "other"
    key = str(raw).strip().lower()
    return _LABEL_ALIASES.get(key, "other")


def _is_fake_mode(engine: str | None = None) -> bool:
    if engine == "fake":
        return True
    return os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {"1", "true", "yes"}


def _generate_qwen_json(
    system_prompt: str,
    user_prompt: str,
    *,
    max_new_tokens: int = 768,
    max_input_tokens: int = 4096,
) -> dict[str, Any] | None:
    """로컬 캐시된 Qwen2.5 로 JSON 응답을 생성한다 (공유 슬롯 대여 + 실패 시 None).

    긴 입력을 tokenizer(truncation=True) 로 자르면 채팅 템플릿 끝의
    `<|im_start|>assistant` 토큰까지 잘려 JSON 생성이 통째로 실패하므로,
    템플릿 적용 전에 user_prompt 토큰 길이를 안전하게 맞춘다.
    """
    if _is_fake_mode():
        return None
    try:
        import torch

        with acquire_qwen_lm(_DEFAULT_LLM_MODEL) as pair:
            tokenizer, model = pair
            safe_user = user_prompt
            # 시스템 프롬프트 + 채팅 템플릿 오버헤드를 제외한 user 토큰 상한 계산
            sys_tokens = len(tokenizer.encode(system_prompt, add_special_tokens=False))
            user_budget = max(512, max_input_tokens - sys_tokens - 128)
            user_ids = tokenizer.encode(safe_user, add_special_tokens=False)
            if len(user_ids) > user_budget:
                safe_user = tokenizer.decode(user_ids[:user_budget], skip_special_tokens=True)

            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": safe_user},
            ]
            prompt = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
            inputs = tokenizer(prompt, return_tensors="pt", truncation=False)
            if torch.cuda.is_available():
                inputs = {k: v.to(model.device) for k, v in inputs.items()}
            input_len = inputs["input_ids"].shape[-1]
            with torch.inference_mode():
                out = model.generate(
                    **inputs,
                    max_new_tokens=max_new_tokens,
                    do_sample=False,
                    pad_token_id=tokenizer.eos_token_id,
                )
            raw = tokenizer.decode(out[0][input_len:], skip_special_tokens=True).strip()
        if "```json" in raw:
            raw = raw.split("```json", 1)[-1].split("```", 1)[0].strip()
        elif "```" in raw:
            raw = raw.split("```", 1)[-1].split("```", 1)[0].strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end > start:
            parsed = json.loads(raw[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
    except Exception as exc:
        logger.warning("로컬 Qwen JSON 생성 폴백: %s", exc)
    return None


def _rule_classify_one(text: str) -> tuple[str, float]:
    cleaned = text.strip()
    if not cleaned:
        return "other", 0.4
    if _SOCIAL_SHORT_RE.match(cleaned):
        return "social", 0.82
    low = cleaned.lower()
    for label, keywords in _RULE_PATTERNS:
        hits = sum(1 for kw in keywords if kw in low)
        if hits > 0:
            conf = min(0.92, 0.68 + 0.08 * hits)
            return label, round(conf, 3)
    if len(cleaned) <= 6:
        return "social", 0.62
    return "other", 0.50


def _try_klue_roberta_classify(utterances: list[dict[str, Any]]) -> dict[int, tuple[str, float]]:
    """`KLUE_MODEL_DIR` 이 설정돼 있으면 파인튜닝된 KLUE-RoBERTa 로 13종 분류를 수행한다."""
    model_dir = (os.environ.get("KLUE_MODEL_DIR") or "").strip()
    if not model_dir or not Path(model_dir).is_dir():
        return {}
    try:
        from teamflow.meeting.utterance_types import KlueRobertaClassifier

        def _loader() -> Any:
            clf = KlueRobertaClassifier(model_dir=model_dir)
            clf._ensure_loaded()
            return clf

        out: dict[int, tuple[str, float]] = {}
        with registry.acquire(
            "klue_utterance",
            model_name=f"klue-roberta:{Path(model_dir).name}",
            tier="semantic",
            estimated_vram_mb=650,
            idle_ttl_sec=600.0,
            loader=_loader,
            exclusive=True,
        ) as clf:
            for i, u in enumerate(utterances):
                res = clf.classify(str(u.get("text", "")))
                lbl = _normalize_label(res.label)
                out[i] = (lbl, round(float(res.confidence), 3))
        return out
    except Exception as exc:
        logger.warning("KLUE-RoBERTa 로드/분류 폴백: %s", exc)
        return {}


def classify_utterances(
    utterances: list[dict[str, Any]],
    *,
    mode: str = "hybrid",  # rules | neural | llm | hybrid | fake
) -> dict[str, Any]:
    """한국어 13종 발화유형 분류 (`vocab.UtteranceType` 소문자 13종 단일 어휘)."""
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    used_engine = "korean-rules-v2"

    rule_preds = [_rule_classify_one(str(u.get("text", ""))) for u in utterances]
    neural_map: dict[int, tuple[str, float]] = {}

    meaningful_total = sum(
        len(re.findall(r"[가-힣a-zA-Z0-9]", str(u.get("text", "")))) for u in utterances
    )

    if (
        mode in {"neural", "llm", "hybrid"}
        and not _is_fake_mode(mode)
        and utterances
        and meaningful_total >= 4
    ):
        # 1순위: 로컬 파인튜닝 KLUE-RoBERTa 아티팩트
        klue_preds = _try_klue_roberta_classify(utterances)
        if klue_preds:
            neural_map = klue_preds
            used_engine = "klue-roberta"
        else:
            # 2순위: 로컬 Qwen2.5 16발화 단위 청크 배치 분할 (40건 초과 침묵 절삭 방지)
            label_list = ", ".join(UTTERANCE_LABELS.keys())
            sys_p = (
                "당신은 한국어 팀 회의 발화유형 분류기입니다. "
                f"각 발화를 다음 13개 소문자 라벨 중 정확히 하나로 분류하세요: {label_list}. "
                '반드시 {"items": [{"index": 0, "label": "decision", "confidence": 0.9}]} '
                "형식 JSON만 출력하세요."
            )
            batch_size = 16
            for offset in range(0, len(utterances), batch_size):
                chunk = utterances[offset : offset + batch_size]
                batch_lines = [
                    f"[{offset + j}] {u.get('speaker', '화자')}: {str(u.get('text', ''))[:240]}"
                    for j, u in enumerate(chunk)
                ]
                parsed = _generate_qwen_json(sys_p, "\n".join(batch_lines), max_new_tokens=900)
                if parsed and isinstance(parsed.get("items"), list):
                    for item in parsed["items"]:
                        if not isinstance(item, dict):
                            continue
                        try:
                            idx = int(item["index"])
                            lbl = _normalize_label(str(item.get("label") or ""))
                            conf = float(item.get("confidence", 0.8))
                            if 0 <= idx < len(utterances) and lbl in UTTERANCE_LABELS:
                                neural_map[idx] = (lbl, round(max(0.1, min(0.99, conf)), 3))
                        except Exception:
                            continue
            if neural_map:
                if len(neural_map) == len(utterances):
                    used_engine = f"{_DEFAULT_LLM_MODEL} (neural-fewshot)"
                else:
                    used_engine = f"{_DEFAULT_LLM_MODEL} + rules (partial)"

    distribution: dict[str, int] = {}
    req_cues = ("부탁", "해 주세요", "해주세요", "맡아 주", "담당해")
    for i, u in enumerate(utterances):
        r_lbl, r_conf = rule_preds[i]
        lbl, conf = neural_map.get(i, (r_lbl, r_conf))
        txt_clean = str(u.get("text", "")).strip()
        # QA-07: 의문문("...건가요?")을 소형 LLM 이 'request' 로 오분류해 '답변 없는 질문'과
        # 어긋나는 현상 방지
        if (
            lbl == "request"
            and ("?" in txt_clean or txt_clean.endswith(("인가요", "건가요", "나요", "까요")))
            and not any(rc in txt_clean for rc in req_cues)
        ):
            lbl = "question"
        # P1-02: 영어 약속·결정 발화("I will finish...", "we decided to...")가 'other'로
        # 떨어지지 않도록 규칙 신호 보강
        if lbl == "other" and r_lbl in {"commitment", "decision", "request"}:
            lbl = r_lbl
            conf = max(conf, r_conf)
        distribution[lbl] = distribution.get(lbl, 0) + 1
        results.append(
            {
                "index": i,
                "id": _safe_uid(u, i),
                "speaker": u.get("speaker", "화자"),
                "text": u.get("text", ""),
                "label": lbl,
                "label_ko": UTTERANCE_LABELS[lbl],
                "confidence": conf,
                "rule_label": r_lbl,
            }
        )

    return {
        "engine": used_engine,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "labels": UTTERANCE_LABELS,
        "distribution": distribution,
        "items": results,
    }


_BACKCHANNEL_WORDS = frozenset(
    {
        "네",
        "예",
        "응",
        "어",
        "아",
        "음",
        "오",
        "우",
        "네네",
        "예예",
        "응응",
        "맞아",
        "맞아요",
        "맞습니다",
        "그러게",
        "그러게요",
        "그렇죠",
        "그렇군요",
        "알겠습니다",
        "알겠어요",
        "감사합니다",
        "고맙습니다",
        "괜찮아요",
        "좋아요",
        "좋습니다",
        "오케이",
        "ok",
        "okay",
        "yeah",
        "yes",
        "yep",
        "uh",
        "um",
    }
)

_RHETORICAL_TAG_RE = re.compile(
    r"(?:맞죠|알겠죠|그렇죠|그쵸|있잖아|없잖아|괜찮죠|문제\s*없죠|보길래요|어때요)\s*\??$"
)

_HOST_CHECKIN_RE = re.compile(
    r"(?:궁금하신\s*(?:사항|점|내용|거|게)|질문\s*(?:있으신|하실|이나\s*제안|이나\s*추가)|"
    r"추가(?:적인)?\s*(?:안건|질문|의견)|다른\s*(?:의견|질문|궁금)|"
    r"더\s*하실\s*말씀|말씀해\s*주실\s*분|이슈\s*있으신\s*분)"
)


def _is_host_checkin_prompt(text: str) -> bool:
    """'혹시 추가적으로 궁금하신 사항 있으실까요?' 같은 진행자 확인 멘트인지 판별한다."""
    stripped = text.strip()
    if not stripped:
        return False
    # 짧거나 문장 끝부분에 진행자 확인 질문이 있는 경우
    tail = stripped[-80:]
    return bool(_HOST_CHECKIN_RE.search(tail))


def _is_backchannel_only(text: str) -> bool:
    """'네, 네. 네, 네.' 같은 순수 추임새·맞장구 반복 발화인지 판별한다."""
    cleaned = re.sub(r"[^가-힣a-zA-Z0-9\s]", " ", text.lower()).strip()
    if not cleaned:
        return True
    words = [w for w in cleaned.split() if w]
    if not words:
        return True
    if all(w in _BACKCHANNEL_WORDS for w in words):
        return True
    content_tokens = {w for w in _CONTENT_TOKEN_RE.findall(cleaned) if w not in _BACKCHANNEL_WORDS}
    return len(content_tokens) == 0


def _is_rhetorical_or_self_answered_question(text: str) -> bool:
    """긴 설명 중간의 수사적 질문('~볼까요? 일단은 12월 말까지...')을 걸러낸다."""
    stripped = text.strip()
    if not stripped:
        return True
    q_idx = stripped.rfind("?")
    if q_idx != -1:
        trailing = stripped[q_idx + 1 :].strip()
        # 물음표 뒤에 화자 본인이 20자 이상 바로 이어서 설명하면 수사적 전환 질문
        if len(trailing) >= 20:
            return True
        before_q = stripped[: q_idx + 1].strip()
        if _RHETORICAL_TAG_RE.search(before_q):
            return True
    elif _RHETORICAL_TAG_RE.search(stripped):
        return True
    return False


def analyze_inefficiencies(
    utterances: list[dict[str, Any]],
    *,
    use_semantic: bool = True,
    embedding_engine: EmbeddingEngine | None = None,
) -> dict[str, Any]:
    """회의 비효율 5대 관찰 시그널 탐지 (규칙 + `bge-m3` 시맨틱 유사도).

    기여도 불변식 #1/#4 준수:
      - 모든 신호는 판단/경고가 아닌 중립 관찰(`severity="info"`)로 표기한다.
      - 발언 편중(`monologue`)에서도 특정 개인 실명을 지목하지 않는다.
    """
    t0 = time.perf_counter()
    signals: list[dict[str, Any]] = []
    if not utterances:
        return {
            "engine": "empty",
            "latency_ms": 0,
            "signal_count": 0,
            "signals": [],
            "summary": "분석할 발화가 없습니다.",
        }

    texts = [str(u.get("text", "")).strip() for u in utterances]
    eng = embedding_engine or EmbeddingEngine()
    vectors = eng.embed(texts) if use_semantic and texts else None

    # 1) 반복 발언 탐지 (시맨틱 코사인 >= 0.78 또는 어휘 Jaccard >= 0.65)
    #    순수 추임새('네, 네. 네, 네.'), 진행자 확인 멘트('궁금하신 사항 있으실까요?'),
    #    내용 토큰 1개 이하 짧은 발화는 오탐 방지를 위해 제외
    for i in range(1, len(utterances)):
        if (
            len(texts[i]) < 8
            or _is_backchannel_only(texts[i])
            or (len(texts[i]) < 80 and _is_host_checkin_prompt(texts[i]))
        ):
            continue
        toks_i = {
            t for t in _CONTENT_TOKEN_RE.findall(texts[i].lower()) if t not in _BACKCHANNEL_WORDS
        }
        if len(toks_i) < 2:
            continue
        for j in range(max(0, i - 8), i):
            if (
                len(texts[j]) < 8
                or _is_backchannel_only(texts[j])
                or (len(texts[j]) < 80 and _is_host_checkin_prompt(texts[j]))
            ):
                continue
            toks_j = {
                t
                for t in _CONTENT_TOKEN_RE.findall(texts[j].lower())
                if t not in _BACKCHANNEL_WORDS
            }
            if len(toks_j) < 2:
                continue
            sim_sem = (
                cosine_similarity(vectors[i], vectors[j])
                if vectors is not None
                else 0.0
            )
            sim_lex = (len(toks_i & toks_j) / len(toks_i | toks_j)) if (toks_i and toks_j) else 0.0
            if (use_semantic and sim_sem >= 0.78) or sim_lex >= 0.65:
                best_sim = max(sim_sem, sim_lex)
                signals.append(
                    {
                        "kind": "repetition",
                        "kind_ko": "유사 내용 반복",
                        "severity": "info",
                        "utterance_indices": [j, i],
                        "utterance_ids": [_safe_uid(utterances[j], j), _safe_uid(utterances[i], i)],
                        "score": round(best_sim, 3),
                        "method": "semantic" if (use_semantic and sim_sem >= 0.78) else "lexical",
                        "detail": (
                            f"#{j + 1} 발언과 #{i + 1} 발언의 의미가 유사합니다 "
                            f"(유사도 {best_sim:.0%})."
                        ),
                    }
                )
                break

    # 2) 주제 급이탈 (연속 3발화 중심 벡터와 급격한 유사도 저하)
    # bge-m3 밀집 임베딩은 무관한 한국어 문장 간 0.41~0.49, 정상 회의 흐름은 0.55+ 분포를
    # 보이므로 하드 임계(0.45) + 직전 3발화와 어휘 겹침 0건일 때 소프트 임계(0.51)를 적용한다.
    drift_hard = 0.45 if "bge-m3" in eng.effective_engine else 0.22
    drift_soft = 0.51 if "bge-m3" in eng.effective_engine else 0.22
    if use_semantic and vectors is not None and len(utterances) >= 4:
        for i in range(3, len(utterances)):
            if len(texts[i]) < 10 or _is_backchannel_only(texts[i]):
                continue
            cur_toks = {
                t
                for t in _CONTENT_TOKEN_RE.findall(texts[i].lower())
                if t not in _BACKCHANNEL_WORDS
            }
            if len(cur_toks) < 2:
                continue
            prev_centroid = vectors[i - 3 : i].mean(axis=0)
            sim = cosine_similarity(vectors[i], prev_centroid)
            prev_toks = set(_CONTENT_TOKEN_RE.findall(" ".join(texts[i - 3 : i]).lower()))
            no_lex_overlap = not (cur_toks & prev_toks)
            if sim < drift_hard or (no_lex_overlap and sim < drift_soft):
                signals.append(
                    {
                        "kind": "topic_drift",
                        "kind_ko": "주제 급이탈 가능성",
                        "severity": "info",
                        "utterance_indices": [i],
                        "utterance_ids": [_safe_uid(utterances[i], i)],
                        "score": round(sim, 3),
                        "method": "semantic",
                        "detail": (
                            f"#{i + 1} 발언이 직전 3개 발언 흐름과 주제가 크게 다릅니다 "
                            f"(앞선 대화와 관련도 {sim:.0%})."
                        ),
                    }
                )

    # 3) 발화 겹침 급증 (타임스탬프 기반 · 동일 화자의 연속 발언은 겹침으로 치지 않음, QA-07)
    overlaps = 0
    overlap_indices: list[int] = []
    for i in range(1, len(utterances)):
        prev_spk = str(utterances[i - 1].get("speaker", "")).strip()
        cur_spk = str(utterances[i].get("speaker", "")).strip()
        if prev_spk and cur_spk and prev_spk == cur_spk:
            continue
        prev_end = float(utterances[i - 1].get("end_sec", 0.0) or 0.0)
        cur_start = float(utterances[i].get("start_sec", 0.0) or 0.0)
        if prev_end > 0 and cur_start > 0 and cur_start < prev_end - 0.15:
            overlaps += 1
            overlap_indices.append(i)
    if overlaps >= 2:
        signals.append(
            {
                "kind": "overlap_spike",
                "kind_ko": "발언 겹침 빈번",
                "severity": "info",
                "utterance_indices": overlap_indices[:5],
                "utterance_ids": [_safe_uid(utterances[idx], idx) for idx in overlap_indices[:5]],
                "score": float(overlaps),
                "method": "timestamp",
                "detail": f"발언 구간이 겹친 지점이 {overlaps}회 관찰되었습니다.",
            }
        )

    # 4) 단독 장시간 발언 (4발화 이상·2인 이상, 특정 개인 실명 비노출 — 불변식 #1 준수)
    speaker_chars: dict[str, int] = {}
    for u in utterances:
        spk = str(u.get("speaker", "화자"))
        speaker_chars[spk] = speaker_chars.get(spk, 0) + len(str(u.get("text", "")))
    total_chars = sum(speaker_chars.values())
    if len(utterances) >= 4 and len(speaker_chars) >= 2 and total_chars > 80:
        top_spk, top_len = max(speaker_chars.items(), key=lambda kv: kv[1])
        share = top_len / total_chars
        if share >= 0.68:
            top_indices = [i for i, u in enumerate(utterances) if u.get("speaker") == top_spk][:5]
            signals.append(
                {
                    "kind": "monologue",
                    "kind_ko": "발언 비중 편중",
                    "severity": "info",
                    "utterance_indices": top_indices,
                    "utterance_ids": [_safe_uid(utterances[idx], idx) for idx in top_indices],
                    "score": round(share, 3),
                    "method": "distribution",
                    "detail": (
                        f"한 참여자의 발언 분량이 전체의 {share:.0%}로 집중되어 있습니다 "
                        "(누구인지가 아니라 회의 진행 균형 참고용 관찰입니다)."
                    ),
                }
            )

    # 5) 미응답 질문 (질문 이후 후속 3발화 안에 타 화자의 응답/관련 발언이 없으면 탐지)
    answer_cues = (
        "네",
        "예",
        "응",
        "맞아",
        "그래",
        "좋아",
        "그럼",
        "일단",
        "저희",
        "제가",
        "우리",
        "아직",
        "보통",
        "그건",
        "때문",
        "입니다",
        "예요",
        "할게",
        "하겠",
        "결정",
        "확정",
    )
    for i, u in enumerate(utterances):
        txt = texts[i]
        if "?" not in txt and not txt.endswith(("까요", "나요", "가요", "인가요")):
            continue
        if _is_rhetorical_or_self_answered_question(txt) or _is_host_checkin_prompt(txt):
            continue
        q_speaker = str(u.get("speaker", ""))
        q_tokens = set(_CONTENT_TOKEN_RE.findall(txt.lower()))
        following_indices = list(range(i + 1, min(len(utterances), i + 4)))
        if not following_indices:
            signals.append(
                {
                    "kind": "unanswered_question",
                    "kind_ko": "답변 없는 질문",
                    "severity": "info",
                    "utterance_indices": [i],
                    "utterance_ids": [_safe_uid(u, i)],
                    "score": 1.0,
                    "method": "discourse",
                    "detail": f"#{i + 1} 질문 이후 후속 응답 없이 회의가 끝났습니다.",
                }
            )
            continue

        answered = False
        for j in following_indices:
            f_spk = str(utterances[j].get("speaker", ""))
            f_txt = texts[j]
            if f_spk and q_speaker and f_spk == q_speaker:
                # 같은 화자가 바로 다음 턴에서 질문을 스스로 풀어 설명한 경우 수사적 질문으로 처리
                if j == i + 1 and "?" not in f_txt and len(f_txt) >= 25:
                    answered = True
                    break
                continue
            # 다음 화자 발언이 또 질문만 던지면 응답으로 보지 않는다.
            if "?" in f_txt and not any(c in f_txt for c in answer_cues):
                continue
            f_tokens = set(_CONTENT_TOKEN_RE.findall(f_txt.lower()))
            lex_overlap = (len(q_tokens & f_tokens) / max(1, len(q_tokens))) if q_tokens else 0.0
            sem_sim = (
                cosine_similarity(vectors[i], vectors[j])
                if vectors is not None
                else 0.0
            )
            if any(c in f_txt for c in answer_cues) or lex_overlap >= 0.20 or sem_sim >= 0.45:
                answered = True
                break
        if not answered:
            signals.append(
                {
                    "kind": "unanswered_question",
                    "kind_ko": "답변 없는 질문",
                    "severity": "info",
                    "utterance_indices": [i],
                    "utterance_ids": [_safe_uid(u, i)],
                    "score": 0.85,
                    "method": "semantic" if vectors is not None else "discourse",
                    "detail": (
                        f"#{i + 1} 질문 이후 이어진 3개 발언에서 "
                        "직접 응답이 확인되지 않았습니다."
                    ),
                }
            )

    return {
        "engine": eng.effective_engine if use_semantic else "lexical-rules",
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "signal_count": len(signals),
        "signals": signals,
    }


def parse_korean_due_date(text: str, *, today: date | None = None) -> str | None:
    """한국어 명시/상대 날짜('12월 20일', '이번 주 금요일', '내일')를 ISO 날짜로 파싱.

    명시 날짜(MM월 DD일) → 요일 표현 → 상대 단어(오늘/내일/모레, 단어 경계 검증) 순으로
    우선 적용해 '오늘 회의에서 12월 20일까지' 나 '안내일정' 오매칭을 방지한다.
    """
    ref = today or date.today()

    # 1) 명시적 월/일 ('12월 20일') 최우선
    m_md = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", text)
    if m_md:
        try:
            month, day = int(m_md.group(1)), int(m_md.group(2))
            next_yr = (month, day) < (ref.month, ref.day) and (ref.month - month) > 6
            year = ref.year + (1 if next_yr else 0)
            return date(year, month, day).isoformat()
        except ValueError:
            pass

    # 2) 요일 표현 ('이번 주 금요일', '다음 주 수요일')
    weekdays = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}
    m_wd = re.search(r"(이번\s*주|다음\s*주)?\s*([월화수목금토일])요일", text)
    if m_wd:
        prefix = (m_wd.group(1) or "").replace(" ", "")
        target_wd = weekdays[m_wd.group(2)]
        delta = target_wd - ref.weekday()
        if prefix == "다음주" or delta < 0:
            delta += 7
        return (ref + timedelta(days=delta)).isoformat()

    # 3) 상대 날짜 단어 (단어 앞 한글/영문 결합 차단 → '안내일정' 오매칭 방지)
    if re.search(r"(?<![가-힣a-zA-Z0-9])내일(?![가-힣a-zA-Z0-9]|정)", text) or re.search(
        r"(?<![가-힣a-zA-Z0-9])내일(?:까지|중|오전|오후|안|내로|로|에)", text
    ):
        return (ref + timedelta(days=1)).isoformat()
    if re.search(r"(?<![가-힣a-zA-Z0-9])모레(?:까지|중|오전|오후|안|내로|로|에|\b)", text):
        return (ref + timedelta(days=2)).isoformat()
    if re.search(r"(?<![가-힣a-zA-Z0-9])오늘(?:까지|중|오전|오후|안|내로|밤|마감|\b)", text):
        return ref.isoformat()

    # 4) 영어 상대 날짜 표현 (P1-02: 'by this Friday', 'next Monday', 'tomorrow')
    low = text.lower()
    en_weekdays = {
        "monday": 0,
        "tuesday": 1,
        "wednesday": 2,
        "thursday": 3,
        "friday": 4,
        "saturday": 5,
        "sunday": 6,
    }
    m_en_wd = re.search(
        r"\b(this|next)?\s*(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        low,
    )
    if m_en_wd:
        en_prefix = m_en_wd.group(1) or ""
        target_wd = en_weekdays[m_en_wd.group(2)]
        delta = target_wd - ref.weekday()
        if en_prefix == "next":
            delta = delta + 7 if delta <= 0 else delta + 7 if delta < 3 else delta
        elif delta < 0:
            delta += 7
        return (ref + timedelta(days=delta)).isoformat()
    if re.search(r"\bday after tomorrow\b", low):
        return (ref + timedelta(days=2)).isoformat()
    if re.search(r"\btomorrow\b", low):
        return (ref + timedelta(days=1)).isoformat()
    if re.search(r"\btoday\b", low):
        return ref.isoformat()
    return None


_TRAILING_ACTION_NOUNS = (
    "정리",
    "작성",
    "준비",
    "검토",
    "수정",
    "점검",
    "세팅",
    "발주",
    "예약",
    "구현",
    "개발",
    "배포",
    "테스트",
    "연동",
    "업데이트",
    "제작",
    "디자인",
    "인쇄",
    "초안",
    "공유",
    "제출",
    "완료",
    "확정",
)


def _clean_task_title(raw: str) -> str:
    """할 일 제목에서 구어체 서두·마감 부사구·종결 어미를 걷어 깔끔한 업무명으로 다듬는다."""
    cleaned = " ".join(raw.strip().split())
    # 앞쪽 구어체 추임새/동의/인칭 반복 제거 ("네. 동의합니다. 제가 이번 주 금요일까지 ...")
    filler_re = re.compile(
        r"^(?:(?:네|예|응|어|아|좋아요|좋습니다|고맙습니다|감사합니다|맞아요|알겠습니다|"
        r"동의합니다|그럼|그러면|그래서|그리고|제가|저는|오늘\s*회의에서(?:는)?|"
        r"sounds\s+great|thank\s+you|thanks|sure|okay|alright|great|i\s+will|i'll)"
        r"[\s,.!?~]+)+",
        re.IGNORECASE,
    )
    cleaned = filler_re.sub("", cleaned).strip()
    # 앞쪽 마감 부사구 제거 ("이번 주 목요일 오후 3시까지", "내일 오전까지", "수요일까지")
    cleaned = re.sub(
        r"^(?:(?:오늘|내일|모레|이번\s*주|다음\s*주)?\s*"
        r"(?:[월화수목금토일]요일|\d{1,2}\s*월\s*\d{1,2}\s*일)?\s*"
        r"(?:오전|오후|저녁|밤)?\s*(?:\d{1,2}\s*시(?:\s*\d{1,2}\s*분)?\s*)?까지[\s,]*)+",
        "",
        cleaned,
    ).strip()

    # 구어체 중간 접속 표현을 깔끔한 명사구로 정제 ("~을 정리하고 ", "~도 키워야 하고 ")
    cleaned = re.sub(r"([가-힣a-zA-Z0-9]+)(?:을|를)\s*정리하고\s+", r"\1 정리 및 ", cleaned)
    cleaned = re.sub(r"([가-힣a-zA-Z0-9]+)(?:도|을|를)\s*키워야\s*하고\s+", r"\1 확대 및 ", cleaned)
    cleaned = re.sub(
        r"(?:도|을|를)?\s*(?:오늘\s*회의에서\s*)?(?:같이|함께)\s+"
        r"(?=(?:정리|작성|준비|검토|수정|점검|공유|진행|완료|마무리))",
        " ",
        cleaned,
    )

    # 행동 명사를 살려야 하는 종결형 ("~을 준비해서 공유하겠습니다" -> "~ 준비")
    def _keep_action_noun(match: re.Match[str]) -> str:
        noun = match.group(1)
        return f" {noun}"

    cleaned = re.sub(
        r"\s*(?:을|를|도)?\s*(준비|정리|작성|수정|점검|검토|제작|발주|세팅|업데이트)"
        r"해서\s*(?:공유|전달|제출|올려)?(?:하겠습니다|할게요|드리겠습니다|드릴게요)[.!?~]*$",
        _keep_action_noun,
        cleaned,
    ).strip()
    cleaned = re.sub(
        r"\s*(?:을|를|도)?\s*(?:끝내서\s*(?:공유|전달|제출)?(?:하겠습니다|할게요|드리겠습니다|드릴게요)|"
        r"맡아서\s*(?:정리|작성|진행|준비|검토|공유|수정|점검)(?:하겠습니다|할게요)?|"
        r"(?:완료|마무리|진행|공유)(?:하겠습니다|할게요|드리겠습니다|드릴게요)|"
        r"하기로\s*했습니다|맡을게요|맡겠습니다|하겠습니다|할게요|드리겠습니다|드릴게요|"
        r"부탁드립니다|부탁드려요)[.!?~]*$",
        "",
        cleaned,
    ).strip()
    # 영어 후미 마감 표현 및 "and share it with the team" 정리
    cleaned = re.sub(
        r"\s*(?:and\s+share\s+it(?:\s+with\s+the\s+team)?)?\s*"
        r"(?:by\s+(?:this|next)?\s*(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
        r"|tomorrow|today)[.!?~]*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    # 잘린 후미 조사·부사 정리 ("...오늘 회의에서 같이", "...맡아서")
    cleaned = re.sub(r"\s*(?:오늘\s*회의에서\s*)?(?:같이|함께|맡아서)$", "", cleaned).strip()
    # 중복 행동 명사 제거 ("초안 정리 정리" -> "초안 정리")
    for noun in _TRAILING_ACTION_NOUNS:
        cleaned = re.sub(rf"({noun})\s+{noun}$", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).rstrip("을를도.,!?~ ").strip()
    if cleaned and cleaned[0].isascii() and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return (cleaned or raw.strip())[:100]


_EMPTY_ITEM_RE = re.compile(
    r"^(?:없음|해당\s*없음|특이\s*사항\s*없음|별도\s*없음|"
    r"다음\s*(?:회의\s*)?안건\s*없음|미해결\s*(?:쟁점|항목|이슈)\s*없음|"
    r"결정\s*(?:사항)?\s*없음|간결한\s*업무명|핵심\s*결정|결정\s*\d+|"
    r"핵심\s*미해결|미해결\s*\d+|다음\s*안건\s*\d*|none|n/a|na|null|nil|-+)$",
    re.IGNORECASE,
)

_CJK_HAN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CJK_KO_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("流程", "절차"),
    ("文档", "문서"),
    ("总结", "요약"),
    ("会议", "회의"),
    ("团队", "팀"),
    ("问题", "문제"),
    ("计划", "계획"),
    ("任务", "업무"),
    ("决定", "결정"),
    ("讨论", "논의"),
    ("更新", "업데이트"),
    ("内容", "내용"),
    ("进展", "진행"),
    ("建议", "제안"),
)


def _sanitize_llm_korean_text(text: str, *, complete_sentence: bool = False) -> str:
    """소형 Qwen 모델의 중국어 한자 혼입('流程')과 끝문장 잘림을 정제한다."""
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return ""
    if _CJK_HAN_RE.search(cleaned):
        for zh, ko in _CJK_KO_REPLACEMENTS:
            cleaned = cleaned.replace(zh, ko)
        cleaned = _CJK_HAN_RE.sub("", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if (
        complete_sentence
        and cleaned
        and not re.search(r"(?:[.!?\"'”’]|[다요음함임됨])$", cleaned)
    ):
        # 끝부분이 조사·명사 파편으로 끊긴 경우 마지막 완결 문장까지만 보존
        last_end = max(cleaned.rfind("."), cleaned.rfind("!"), cleaned.rfind("?"))
        if last_end >= 20:
            cleaned = cleaned[: last_end + 1].strip()
    return cleaned


def _as_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for x in raw:
        if x is None:
            continue
        s = _sanitize_llm_korean_text(str(x))
        if not s or _EMPTY_ITEM_RE.fullmatch(s):
            continue
        out.append(s)
    return out


_EMPTY_HINT_TOKENS = frozenset({"null", "none", "nil", "n/a", "na", "없음", "미정", "미지정", "-"})


def _clean_optional_hint(raw: Any) -> str | None:
    """LLM 이 JSON null 대신 문자열 'null'/'none' 등을 출력하는 경우 안전하게 None 으로 정규화."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val or val.lower() in _EMPTY_HINT_TOKENS:
        return None
    return val


def _parse_evidence_ids(raw_ev: Any, valid_ids: set[int]) -> list[int]:
    """LLM 이 `[2]`, `["2"]`, `["#2"]`, `["[#2]"]` 어느 형태로 반환해도 안전하게 검증·파싱한다."""
    if not isinstance(raw_ev, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for eid in raw_ev:
        if isinstance(eid, bool):
            continue
        parsed_id: int | None = None
        if isinstance(eid, int):
            parsed_id = eid
        elif isinstance(eid, str):
            m = re.fullmatch(r"\s*\[?#?(\d+)\]?\s*", eid)
            if m:
                parsed_id = int(m.group(1))
        if parsed_id is not None and parsed_id in valid_ids and parsed_id not in seen:
            seen.add(parsed_id)
            out.append(parsed_id)
    return out


_EN_WEEKDAY_TO_KO: tuple[tuple[str, str], ...] = (
    ("monday", "월요일"),
    ("tuesday", "화요일"),
    ("wednesday", "수요일"),
    ("thursday", "목요일"),
    ("friday", "금요일"),
    ("saturday", "토요일"),
    ("sunday", "일요일"),
)

_DECISION_CUES = (
    "결정했습니다",
    "결정했",
    "확정하기로",
    "확정했습니다",
    "하기로 결정",
    "채택했습니다",
    "we decided",
    "decided to",
    "agreed to",
)

_PURE_DECISION_OR_GREETING_RE = re.compile(
    r"(?:결정했습니다|확정하기로|확정했습니다|채택했습니다|동의합니다|"
    r"감사합니다|고맙습니다|안녕하세요|수고하셨습니다)"
)


def _sanitize_summary_and_decisions(
    summary: str,
    decisions: list[str],
    utterances: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    """소형 LLM 의 영→한 음차 깨짐, 요일 오역('Monday'→'목요일'), 결정 누락을 보정한다."""
    all_src = " ".join(str(u.get("text", "")) for u in utterances)
    all_src_low = all_src.lower()

    def _fix_text(t: str) -> str:
        fixed = re.sub(r"보스\s*(?:Booth\s*)?디모", "부스 데모", t, flags=re.IGNORECASE)
        fixed = re.sub(r"부스\s*디모", "부스 데모", fixed)
        fixed = re.sub(r"Booth\s*디모", "부스 데모", fixed, flags=re.IGNORECASE)
        if re.search(r"\bthis\s+friday\b", all_src_low):
            fixed = fixed.replace("내일 금요일", "이번 주 금요일")
        return fixed

    summary = _fix_text(summary)
    decisions = [_fix_text(d) for d in decisions]

    # 영어 원문의 요일('next Monday', 'this Friday')과 한국어 요약 요일이 어긋난 경우 보정
    present_en_ko = [
        (en_w, ko_w)
        for en_w, ko_w in _EN_WEEKDAY_TO_KO
        if re.search(rf"\b{en_w}\b", all_src_low)
    ]
    absent_ko_days = [
        ko_w
        for en_w, ko_w in _EN_WEEKDAY_TO_KO
        if ko_w not in all_src and not re.search(rf"\b{en_w}\b", all_src_low)
    ]

    def _fix_weekdays(t: str) -> str:
        fixed = t
        # 'next <weekday>' -> '다음 주 <ko_weekday>', 'this <weekday>' -> '이번 주 <ko_weekday>'
        for en_prefix, ko_prefix, ko_pat in (
            ("next", "다음 주", r"다음\s*주"),
            ("this", "이번 주", r"이번\s*주"),
        ):
            matched_pref = [
                ko_w
                for en_w, ko_w in _EN_WEEKDAY_TO_KO
                if re.search(rf"\b{en_prefix}\s+{en_w}\b", all_src_low)
            ]
            if len(matched_pref) == 1:
                expected_ko = matched_pref[0]
                for wrong_ko in absent_ko_days:
                    fixed = re.sub(
                        rf"{ko_pat}\s*{wrong_ko}",
                        f"{ko_prefix} {expected_ko}",
                        fixed,
                    )
        if len(present_en_ko) == 1:
            _, expected_ko = present_en_ko[0]
            if expected_ko not in fixed:
                for wrong_ko in absent_ko_days:
                    if wrong_ko in fixed:
                        fixed = fixed.replace(wrong_ko, expected_ko)
                        break
        return fixed

    summary = _fix_weekdays(summary)
    decisions = [_fix_weekdays(d) for d in decisions]

    # 발언에 명시적 결정 표현('decided to', '결정했습니다')이 있는데 decisions 가 비면 보완
    if not decisions:
        for u in utterances:
            txt = " ".join(str(u.get("text", "")).split())
            if not txt:
                continue
            low = txt.lower()
            if any(cue in low for cue in _DECISION_CUES):
                cleaned_dec = re.sub(
                    r"^(?:안녕하세요|반갑습니다|hello\s+everyone|hi\s+everyone|hi\s+all)"
                    r"[\s,.!?~]+",
                    "",
                    txt,
                    flags=re.IGNORECASE,
                ).strip()
                if cleaned_dec:
                    decisions.append(cleaned_dec)
    return summary, decisions


def _is_task_commitment_utterance(text: str) -> bool:
    """발언이 화자 본인의 구체적 업무 수행 약속(commitment)인지 판별한다."""
    low = text.lower().strip()
    if not low or "?" in low:
        return False
    strong_kws = (
        "맡아서",
        "맡을게",
        "맡겠",
        "구현하겠",
        "구현할게",
        "작성해서",
        "작성하겠",
        "작성할게",
        "공유하겠",
        "공유할게",
        "공유드릴게",
        "공유드리겠",
        "정리해서",
        "정리하겠",
        "정리할게",
        "올려둘게",
        "올려드리",
        "준비해서",
        "준비할게",
        "준비하겠",
        "보내드릴게",
        "보내드리겠",
        "만들어둘게",
        "점검하겠",
        "점검할게",
        "검토하겠",
        "검토할게",
        "제출하겠",
        "제출할게",
        "완료하겠",
        "완료할게",
        "마무리하겠",
        "마무리할게",
        "끝내서",
        "수정하겠",
        "수정할게",
        "수정해서",
        "발주하겠",
        "발주할게",
        "예약하겠",
        "예약할게",
        "세팅하겠",
        "세팅할게",
        "업데이트하겠",
        "업데이트할게",
        "진행하겠",
        "진행할게",
        "i will ",
        "i'll ",
    )
    if any(k in low for k in strong_kws):
        # 단순 결정/인사 문장("진행하기로 결정했습니다")은 업무가 아니라 결정으로 분리
        return not (
            _PURE_DECISION_OR_GREETING_RE.search(text)
            and not re.search(
                r"(?:까지|제가|저는|맡아서|완료하|끝내서|공유드|작성하|정리하|준비하)", text
            )
        )
    # 마감일('까지') 또는 1인칭('제가'/'저는') + 실행 의지 어미('하겠습니다'/'할게요'/'드릴게요')
    return bool(
        re.search(r"(?:까지|제가|저는)", text)
        and re.search(r"(?:하겠습니다|할게요|드리겠습니다|드릴게요)[.!?~]*$", text)
        and not _PURE_DECISION_OR_GREETING_RE.search(text)
    )


_LONG_MEETING_CHAR_THRESHOLD = 3_400
_MAP_CHUNK_CHAR_BUDGET = 2_800
_FILLER_TASK_TITLES = frozenset(
    {
        "간결한 업무명",
        "업무명",
        "구체적 업무명",
        "핵심 결정",
        "결정1",
        "미해결1",
        "다음안건1",
        "그 전까지",
        "그전까지",
        "제가 하겠습니다",
        "제가 할게요",
        "하겠습니다",
        "할게요",
        "진행하겠습니다",
        "진행할게요",
        "확인하겠습니다",
        "정리하겠습니다",
        "준비하겠습니다",
        "네",
        "예",
    }
)


def _is_valid_task_title(title: str) -> bool:
    """'그 전까지', '간결한 업무명' 같은 파편·스키마 예시 문자열을 업무 제목에서 배제한다."""
    cleaned = " ".join(title.strip().split()).rstrip(".!?~ ")
    if not cleaned or cleaned in _FILLER_TASK_TITLES or _EMPTY_ITEM_RE.fullmatch(cleaned):
        return False
    if _is_backchannel_only(cleaned):
        return False
    core_chars = re.findall(r"[가-힣a-zA-Z0-9]", cleaned)
    if len(core_chars) < 4:
        return False
    tokens = [t for t in _CONTENT_TOKEN_RE.findall(cleaned.lower()) if t not in _BACKCHANNEL_WORDS]
    return len(tokens) >= 1


def _dedupe_str_items(items: list[str], *, threshold: float = 0.65, limit: int = 12) -> list[str]:
    """토큰 겹침 기준으로 중복·유사 문장을 제거하고 순서대로 유지한다."""
    out: list[str] = []
    seen_toks: list[set[str]] = []
    for raw in items:
        s = " ".join(str(raw).split()).strip()
        if not s or _EMPTY_ITEM_RE.fullmatch(s):
            continue
        toks = set(_CONTENT_TOKEN_RE.findall(s.lower()))
        is_dup = False
        for prev in seen_toks:
            if not toks or not prev:
                if s in out:
                    is_dup = True
                    break
                continue
            ov = len(toks & prev) / max(1, min(len(toks), len(prev)))
            if ov >= threshold:
                is_dup = True
                break
        if not is_dup:
            out.append(s)
            seen_toks.append(toks)
            if len(out) >= limit:
                break
    return out


def _chunk_utterances_for_llm(
    utterances: list[dict[str, Any]],
    *,
    max_chars: int = _MAP_CHUNK_CHAR_BUDGET,
) -> list[tuple[str, set[int]]]:
    """긴 회의록을 발화 경계 기준으로 안전하게 분할한다(원본 #ID 보존)."""
    chunks: list[tuple[str, set[int]]] = []
    cur_lines: list[str] = []
    cur_ids: set[int] = set()
    cur_len = 0
    for i, u in enumerate(utterances):
        uid = _safe_uid(u, i)
        spk = str(u.get("speaker", "화자")).strip() or "화자"
        txt = " ".join(str(u.get("text", "")).split()).strip()
        if not txt or _is_backchannel_only(txt):
            continue
        if len(txt) > 900:
            txt = txt[:900].rstrip() + "…"
        line = f"[#{uid}] {spk}: {txt}"
        if cur_lines and (cur_len + len(line) + 1) > max_chars:
            chunks.append(("\n".join(cur_lines), cur_ids))
            cur_lines = []
            cur_ids = set()
            cur_len = 0
        cur_lines.append(line)
        cur_ids.add(uid)
        cur_len += len(line) + 1
    if cur_lines:
        chunks.append(("\n".join(cur_lines), cur_ids))
    return chunks


def _analyze_long_meeting_map_reduce(
    utterances: list[dict[str, Any]],
    *,
    sys_p: str,
    ref: date,
) -> dict[str, Any] | None:
    """장시간 회의(10~60분+)를 구간별 Map 분석 → 통합 Reduce 요약으로 처리한다.

    단일 프롬프트가 4096 토큰 상한을 넘어 JSON 생성이 깨지는 문제를 구조적으로 해결한다.
    """
    chunks = _chunk_utterances_for_llm(utterances, max_chars=_MAP_CHUNK_CHAR_BUDGET)
    if not chunks:
        return None

    chunk_summaries: list[str] = []
    merged_decisions: list[str] = []
    merged_tasks: list[dict[str, Any]] = []
    merged_unresolved: list[str] = []
    merged_next_agenda: list[str] = []
    succeeded = 0

    for idx, (chunk_text, chunk_valid_ids) in enumerate(chunks, start=1):
        chunk_prompt = (
            f"[회의 구간 {idx}/{len(chunks)}]\n"
            "이 구간의 대화만 바탕으로 실제 합의된 결정·구체적 업무·미해결 쟁점을 추출하세요. "
            "농담, 단순 질문, '네/제가 하겠습니다' 같은 불명확한 파편은 tasks에 넣지 마세요.\n\n"
            f"{chunk_text}"
        )
        part = _generate_qwen_json(sys_p, chunk_prompt, max_new_tokens=768)
        if not part:
            continue
        succeeded += 1
        part_sum = str(part.get("summary") or "").strip()
        if part_sum:
            chunk_summaries.append(f"구간 {idx}: {part_sum}")
        merged_decisions.extend(_as_str_list(part.get("decisions")))
        merged_unresolved.extend(_as_str_list(part.get("unresolved_issues")))
        merged_next_agenda.extend(_as_str_list(part.get("next_agenda")))
        raw_tasks = part.get("tasks")
        if isinstance(raw_tasks, list):
            for item in raw_tasks:
                if not isinstance(item, dict):
                    continue
                ev_ids = _parse_evidence_ids(item.get("evidence_ids"), chunk_valid_ids)
                if not ev_ids:
                    continue
                item_copy = dict(item)
                item_copy["evidence_ids"] = ev_ids
                merged_tasks.append(item_copy)

    if succeeded == 0:
        return None

    deduped_decisions = _dedupe_str_items(merged_decisions, limit=10)
    deduped_unresolved = _dedupe_str_items(merged_unresolved, limit=8)
    deduped_agenda = _dedupe_str_items(merged_next_agenda, limit=8)

    # Reduce 단계: 구간 요약들을 3~4문장의 응집된 전체 회의 요약으로 통합
    reduce_sys = (
        "당신은 한국어 팀 프로젝트 회의록 편집자입니다. "
        f"오늘 기준일은 {ref.isoformat()}입니다. "
        "제공된 구간별 요약과 결정사항만 바탕으로 중복을 제거하고 전체 회의의 핵심을 "
        "3~4문장의 자연스러운 순수 한국어 요약(summary)으로 통합하세요. "
        "절대 중국어 한자(예: 流程, 文档 등)를 섞지 말고 모든 문장을 마침표로 완결하세요. "
        "없는 사실을 지어내거나 팀원을 평가하지 마세요. "
        'JSON 키: summary(문자열), decisions(문자열 배열), '
        "unresolved_issues(문자열 배열), next_agenda(문자열 배열)"
    )
    reduce_payload = json.dumps(
        {
            "section_summaries": chunk_summaries,
            "decisions": deduped_decisions,
            "unresolved_issues": deduped_unresolved,
            "next_agenda": deduped_agenda,
            "task_titles": [
                str(t.get("title", "")).strip()
                for t in merged_tasks[:15]
                if str(t.get("title", "")).strip()
            ],
        },
        ensure_ascii=False,
    )
    reduced = _generate_qwen_json(reduce_sys, reduce_payload, max_new_tokens=640)
    raw_final_summary = (
        str(reduced.get("summary") or "").strip()
        if reduced and str(reduced.get("summary") or "").strip()
        else " ".join(s.split(": ", 1)[-1] for s in chunk_summaries[:3])
    )
    final_summary = _sanitize_llm_korean_text(raw_final_summary, complete_sentence=True)
    final_decisions = (
        _dedupe_str_items(_as_str_list(reduced.get("decisions")), limit=10)
        if reduced and _as_str_list(reduced.get("decisions"))
        else deduped_decisions
    )
    final_unresolved = (
        _dedupe_str_items(_as_str_list(reduced.get("unresolved_issues")), limit=8)
        if reduced and _as_str_list(reduced.get("unresolved_issues"))
        else deduped_unresolved
    )
    final_agenda = (
        _dedupe_str_items(_as_str_list(reduced.get("next_agenda")), limit=8)
        if reduced and _as_str_list(reduced.get("next_agenda"))
        else deduped_agenda
    )

    return {
        "summary": final_summary,
        "decisions": final_decisions,
        "tasks": merged_tasks,
        "unresolved_issues": final_unresolved,
        "next_agenda": final_agenda,
        "_map_reduce_chunks": len(chunks),
    }


def analyze_meeting(
    utterances: list[dict[str, Any]],
    *,
    mode: str = "hybrid",  # llm | rules | hybrid | fake
    today: date | None = None,
) -> dict[str, Any]:
    """회의록 종합 분석: 요약 · 결정사항 · 업무 후보(근거 연결) · 미해결 쟁점 · 하이라이트."""
    t0 = time.perf_counter()
    if not utterances:
        return {
            "engine": "empty",
            "latency_ms": 0,
            "summary": "",
            "decisions": [],
            "tasks": [],
            "unresolved_issues": [],
            "next_agenda": [],
            "highlights": [],
        }

    # QA-04: 이모지·특수문자만 입력된 경우 LLM 환각("김동현/웹사이트 업데이트") 원천 차단
    meaningful_chars = sum(
        len(re.findall(r"[가-힣a-zA-Z0-9]", str(u.get("text", "")))) for u in utterances
    )
    if meaningful_chars < 6:
        return {
            "engine": "input-guard",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "summary": (
                "분석할 수 있는 의미 있는 회의 문장이 부족합니다. "
                "한국어나 영어로 실제 대화 내용을 입력해 주세요."
            ),
            "decisions": [],
            "tasks": [],
            "unresolved_issues": [],
            "next_agenda": [],
            "highlights": [],
        }

    ref = today or date.today()
    wd_ko = "월화수목금토일"[ref.weekday()]
    formatted = "\n".join(
        f"[#{_safe_uid(u, i)}] {u.get('speaker', '화자')}: {u.get('text', '')}"
        for i, u in enumerate(utterances)
    )
    used_engine = "structured-rules"
    parsed: dict[str, Any] | None = None
    is_long_meeting = len(formatted) > _LONG_MEETING_CHAR_THRESHOLD

    if mode in {"llm", "hybrid"} and not _is_fake_mode(mode):
        sys_p = (
            "당신은 한국어 팀 프로젝트 회의 분석가입니다. "
            f"오늘 기준일은 {ref.isoformat()}({wd_ko}요일)입니다. "
            "반드시 제공된 발화([#ID])만 근거로 삼아 환각 없이 JSON을 출력하세요. "
            "상대 날짜(내일, 금요일, tomorrow, this Friday 등)는 반드시 오늘 기준일로 "
            "계산하고 과거 연도를 지어내지 마세요. "
            "영어 요일은 반드시 정확히 번역하세요(Monday=월요일, Tuesday=화요일, "
            "Wednesday=수요일, Thursday=목요일, Friday=금요일). "
            "발언에 결정·확정·하기로·decided to가 있으면 decisions에 반드시 1건 이상 포함하세요. "
            "발언자가 직접 맡아서 완료·정리·작성·준비·수정·점검·발주·세팅·공유하기로 약속한 "
            "구체적 업무는 빠짐없이 tasks에 넣고 evidence_ids에 정수 ID([2])를 적으세요. "
            "발표 순서·주제 확정·출시일 결정 같은 일반 결정은 decisions에만 넣고 "
            "tasks로 중복 만들지 마세요. "
            "tasks의 title은 구어체('네, 제가 ~하겠습니다')를 뺀 간결한 완결 명사형으로 쓰고, "
            "영어 용어(booth demo→부스 데모, live caption→실시간 자막, checklist→체크리스트)는 "
            "자연스러운 한국어로 표기하세요. "
            "안건이나 미해결 항목이 없으면 빈 배열([])로 두고 '없음' 문자열을 넣지 마세요. "
            "assignee_hint는 직접 맡겠다고 한 화자나 지목된 사람만 적고 불명확하면 null로 두세요. "
            "절대로 팀원을 평가하거나 순위를 매기지 마세요. "
            "중국어 한자를 섞지 말고 순수 한국어로만 작성하며, "
            "스키마 예시 문구 자체를 복사하지 마세요. "
            '스키마: {"summary":"...","decisions":["..."],'
            '"tasks":[{"title":"...","assignee_hint":"이름 또는 null",'
            '"due_date_hint":"YYYY-MM-DD 또는 null","evidence_ids":[1]}],'
            '"unresolved_issues":[],"next_agenda":[]}'
        )
        if is_long_meeting:
            parsed = _analyze_long_meeting_map_reduce(utterances, sys_p=sys_p, ref=ref)
            if parsed:
                used_engine = f"{_DEFAULT_LLM_MODEL} (map-reduce)"
        else:
            parsed = _generate_qwen_json(sys_p, formatted, max_new_tokens=1024)
            if parsed:
                used_engine = _DEFAULT_LLM_MODEL

    valid_ids = {_safe_uid(u, i) for i, u in enumerate(utterances)}
    utt_by_id = {_safe_uid(u, i): u for i, u in enumerate(utterances)}
    valid_speakers = {
        str(u.get("speaker", "")).strip()
        for u in utterances
        if str(u.get("speaker", "")).strip()
    }
    self_commit_cues = (
        "제가",
        "저는",
        "맡아",
        "맡을",
        "하겠습니다",
        "할게요",
        "드리겠습니다",
        "드릴게요",
        "완료하겠",
        "끝내서",
        "마무리하겠",
        "올려둘게",
        "올려드리",
        "보내드릴게",
        "보내둘게",
        "준비할게",
        "정리할게",
        "공유할게",
        "공유하겠",
        "공유드릴게",
        "작성할게",
        "만들어둘게",
        "제출할게",
        "i will ",
        "i'll ",
    )
    generic_speaker_re = re.compile(r"^(?:화자|발언자|참여자)\s*\d+$")
    conversational_prefix_re = re.compile(
        r"^(?:네|예|좋아요|좋습니다|고맙습니다|동의합니다|그럼|그래서|제가|저는)[\s,.!?~]"
    )
    dangling_title_re = re.compile(
        r"(?:같이|함께|에서|하고|맡아서|하겠습니다|할게요|드릴게요|드리겠습니다)[.!?~]*$"
    )

    if parsed:
        summary = _sanitize_llm_korean_text(
            str(parsed.get("summary") or "").strip(), complete_sentence=True
        )
        decisions = _as_str_list(parsed.get("decisions"))
        summary, decisions = _sanitize_summary_and_decisions(summary, decisions, utterances)
        unresolved = _as_str_list(parsed.get("unresolved_issues"))
        next_agenda = _as_str_list(parsed.get("next_agenda"))
        tasks = []
        covered_ev_ids: set[int] = set()
        raw_tasks = parsed.get("tasks")
        if isinstance(raw_tasks, list):
            for item in raw_tasks:
                if not isinstance(item, dict) or not str(item.get("title", "")).strip():
                    continue
                ev_ids = _parse_evidence_ids(item.get("evidence_ids"), valid_ids)
                # 근거 발화 ID 가 0건인 업무는 환각 방지를 위해 폐기한다
                if not ev_ids:
                    continue
                # P1-03: 업무 근거 배열에 무관한 단순 의문문(#5)이 섞여 있으면 제거
                if len(ev_ids) > 1:
                    non_q = [
                        eid
                        for eid in ev_ids
                        if "?" not in str(utt_by_id[eid].get("text", ""))
                        and not str(utt_by_id[eid].get("text", ""))
                        .strip()
                        .endswith(("건가요", "인가요", "나요", "까요"))
                    ]
                    if non_q:
                        ev_ids = non_q
                task_title = _sanitize_llm_korean_text(str(item["title"]).strip())[:120]
                if conversational_prefix_re.match(task_title) or dangling_title_re.search(
                    task_title
                ):
                    task_title = _clean_task_title(task_title)
                if not _is_valid_task_title(task_title):
                    continue
                title_toks = set(_CONTENT_TOKEN_RE.findall(task_title.lower()))
                # Map-Reduce 청크 간 중복 업무 제목 제거
                if is_long_meeting and title_toks and any(
                    prev_t
                    and len(title_toks & prev_t) / max(1, min(len(title_toks), len(prev_t))) >= 0.7
                    for prev_t in (
                        set(_CONTENT_TOKEN_RE.findall(t["title"].lower())) for t in tasks
                    )
                ):
                    continue
                # 소형 LLM 이 근거 ID 번호를 1칸 어긋나게 짚은 경우 토큰 일치 최고 발언으로 보정
                # (장시간 회의에서는 이미 청크 내부 유효 ID 로 검증했으므로 전역 치환을 생략)
                if title_toks and not is_long_meeting:
                    best_uid = ev_ids[0]
                    best_txt = str(utt_by_id[best_uid].get("text", "")).lower()
                    best_ov = len(title_toks & set(_CONTENT_TOKEN_RE.findall(best_txt)))
                    for cand_uid, cand_u in utt_by_id.items():
                        cand_txt = str(cand_u.get("text", "")).lower()
                        cand_ov = len(title_toks & set(_CONTENT_TOKEN_RE.findall(cand_txt)))
                        if cand_ov > best_ov:
                            best_ov = cand_ov
                            best_uid = cand_uid
                    if best_uid not in ev_ids and best_ov >= 2:
                        ev_ids = [best_uid]

                assignee_hint = _clean_optional_hint(item.get("assignee_hint"))
                all_ev_text = " ".join(str(utt_by_id[eid].get("text", "")) for eid in ev_ids)
                # QA-04: 입력 화자 목록에도 없고 원문에도 없는 이름 환각("김동현") 차단
                if (
                    assignee_hint
                    and assignee_hint not in valid_speakers
                    and assignee_hint not in all_ev_text
                ):
                    assignee_hint = None
                due_hint = _clean_optional_hint(item.get("due_date_hint"))
                # 근거 발언의 명시/상대 날짜(한국어·영어)를 LLM 임의 연도보다 우선 적용
                for eid in ev_ids:
                    ev_txt = str(utt_by_id[eid].get("text", ""))
                    parsed_due = parse_korean_due_date(ev_txt, today=ref)
                    if parsed_due:
                        due_hint = parsed_due
                        break
                if due_hint:
                    m_iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", due_hint)
                    if not m_iso:
                        due_hint = None
                    else:
                        yr = int(m_iso.group(1))
                        # P1-02: 사전학습 과거 연도('2023-04-17') 환각 차단
                        if yr < ref.year and str(yr) not in all_ev_text:
                            due_hint = None
                first_utt = utt_by_id[ev_ids[0]]
                first_txt = str(first_utt.get("text", ""))
                first_txt_low = first_txt.lower()
                first_spk = _clean_optional_hint(first_utt.get("speaker"))
                is_self_commit = any(k in first_txt_low for k in self_commit_cues)
                if (
                    is_self_commit
                    and first_spk
                    and (assignee_hint is None or assignee_hint not in first_txt)
                ):
                    # 본인이 직접 맡겠다고 자원한 발언이면 다른 팀원으로 오배정되지 않도록 화자 우선
                    assignee_hint = first_spk
                elif (
                    assignee_hint
                    and generic_speaker_re.match(assignee_hint)
                    and first_spk
                    and assignee_hint != first_spk
                    and assignee_hint not in all_ev_text
                ):
                    # P1-05: '화자 1' 발언을 '화자 2' 담당으로 오귀속하는 현상 차단
                    assignee_hint = None
                covered_ev_ids.update(ev_ids)
                tasks.append(
                    {
                        "title": task_title,
                        "assignee_hint": assignee_hint,
                        "due_date_hint": due_hint,
                        "evidence_ids": ev_ids,
                    }
                )
        # 소형 LLM 이 명시적 담당 약속을 누락한 경우 근거 발언으로 보완 (D-01, 단시간 회의 전용)
        if not is_long_meeting and len(utterances) <= 40:
            existing_title_tok_sets = [
                set(_CONTENT_TOKEN_RE.findall(t["title"].lower())) for t in tasks
            ]
            for i, u in enumerate(utterances):
                uid = _safe_uid(u, i)
                if uid in covered_ev_ids:
                    continue
                txt = str(u.get("text", "")).strip()
                if _is_task_commitment_utterance(txt):
                    txt_toks = set(_CONTENT_TOKEN_RE.findall(txt.lower()))
                    # 이미 추출된 업무 제목과 핵심 단어가 크게 겹치면 중복 카드 추가 생략
                    if any(
                        toks and len(toks & txt_toks) / len(toks) >= 0.5
                        for toks in existing_title_tok_sets
                    ):
                        continue
                    spk = _clean_optional_hint(u.get("speaker"))
                    clean_t = _clean_task_title(txt)
                    if not _is_valid_task_title(clean_t):
                        continue
                    existing_title_tok_sets.append(set(_CONTENT_TOKEN_RE.findall(clean_t.lower())))
                    tasks.append(
                        {
                            "title": clean_t,
                            "assignee_hint": spk,
                            "due_date_hint": parse_korean_due_date(txt, today=ref),
                            "evidence_ids": [uid],
                        }
                    )
    else:
        decisions = []
        tasks = []
        unresolved = []
        next_agenda = []
        for i, u in enumerate(utterances):
            uid = _safe_uid(u, i)
            spk = str(u.get("speaker", "화자"))
            txt = str(u.get("text", "")).strip()
            if any(k in txt.lower() for k in ("결정", "확정", "하기로", "채택", "decided")):
                decisions.append(f"[{spk}] {txt}")
            task_kws = ("맡을게", "하겠습니다", "구현", "작성", "검토", "정리하", "까지", "i will ")
            if "?" not in txt and (
                _is_task_commitment_utterance(txt) or any(k in txt.lower() for k in task_kws)
            ):
                clean_t = _clean_task_title(txt)
                if _is_valid_task_title(clean_t):
                    tasks.append(
                        {
                            "title": clean_t,
                            "assignee_hint": spk,
                            "due_date_hint": parse_korean_due_date(txt, today=ref),
                            "evidence_ids": [uid],
                        }
                    )
            if any(k in txt for k in ("미해결", "보류", "추후", "다음 회의", "다시 논의", "고민")):
                unresolved.append(f"[{spk}] {txt}")
            if any(k in txt for k in ("다음 회의", "다음 주 안건", "다음에 논의")):
                next_agenda.append(txt)

        speakers = list(dict.fromkeys(str(u.get("speaker", "화자")) for u in utterances))
        summary = (
            f"참여자 {len(speakers)}명({', '.join(speakers)})의 총 {len(utterances)}개 발언에서 "
            f"결정 {len(decisions)}건, 업무 후보 {len(tasks)}건이 추출되었습니다."
        )

    highlights: list[dict[str, Any]] = []
    for i, u in enumerate(utterances):
        txt = str(u.get("text", "")).strip()
        uid = _safe_uid(u, i)
        reason = None
        if any(k in txt for k in ("결정", "확정", "하기로")):
            reason = "결정"
        elif any(k in txt for k in ("맡을게", "하겠습니다", "담당", "까지")):
            reason = "업무"
        elif any(k in txt for k in ("위험", "리스크", "장애", "지연")):
            reason = "리스크"
        if reason:
            highlights.append(
                {
                    "utterance_id": uid,
                    "speaker": u.get("speaker", "화자"),
                    "start_sec": float(u.get("start_sec", 0.0) or 0.0),
                    "end_sec": float(u.get("end_sec", 0.0) or 0.0),
                    "reason": reason,
                    "text": txt,
                }
            )
    highlights = highlights[:5]

    return {
        "engine": used_engine,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "summary": summary,
        "decisions": decisions,
        "tasks": tasks,
        "unresolved_issues": unresolved,
        "next_agenda": next_agenda,
        "highlights": highlights,
    }


def _has_lexical_overlap(question: str, text: str) -> bool:
    q_toks = set(_CONTENT_TOKEN_RE.findall(question.lower()))
    t_toks = set(_CONTENT_TOKEN_RE.findall(text.lower()))
    if not q_toks or not t_toks:
        return False
    if q_toks & t_toks:
        return True
    # 2글자 부분 문자열(한국어 어간 일치: '인증' in '인증은') 보완
    return any(
        qt in tt or tt in qt
        for qt in q_toks
        if len(qt) >= 2
        for tt in t_toks
        if len(tt) >= 2
    )


def answer_with_citations(
    question: str,
    corpus: list[dict[str, Any]],
    *,
    top_k: int = 5,
    min_score: float | None = None,
    embedding_engine: EmbeddingEngine | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """크로스-미팅 시맨틱 검색 + 근거 강제 Q&A (환각 차단 및 인용 ID 검증)."""
    t0 = time.perf_counter()
    eng = embedding_engine or EmbeddingEngine()
    items = [(str(doc.get("text", "")), doc) for doc in corpus if str(doc.get("text", "")).strip()]

    # 실제 밀집 임베딩(bge-m3)은 비관련 문장 바닥이 ~0.38 이므로 기본 하한 0.50 적용.
    # 경량 ngram-hash 모드에서는 0.20 을 기본값으로 사용하되 명시 전달값은 존중한다.
    probe_min = min_score if min_score is not None else 0.15
    hits = semantic_search(question, items, engine=eng, top_k=top_k, min_score=probe_min)
    is_dense = not eng.effective_engine.startswith("ngram-hash")
    effective_floor = (
        max(0.50, min_score if min_score is not None else 0.50)
        if is_dense
        else (min_score if min_score is not None else 0.20)
    )
    filtered_hits = [
        h
        for h in hits
        if h.score >= effective_floor
        and (not is_dense or h.score >= 0.58 or _has_lexical_overlap(question, h.text))
    ]

    citations = [
        {
            "utterance_id": h.metadata.get("utterance_id")
            if h.metadata.get("utterance_id") is not None
            else _safe_uid(h.metadata, h.index),
            "meeting_id": h.metadata.get("meeting_id"),
            "meeting_title": h.metadata.get("meeting_title", ""),
            "speaker": h.metadata.get("speaker", ""),
            "start_sec": h.metadata.get("start_sec", 0.0),
            "text": h.text,
            "similarity": h.score,
        }
        for h in filtered_hits
    ]

    if not citations:
        return {
            "question": question,
            "grounded": False,
            "answer": "질문과 일치하는 회의 발언 근거를 찾지 못했습니다.",
            "citations": [],
            "embedding_engine": eng.effective_engine,
            "llm_engine": "none",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
        }

    valid_cite_ids = {
        int(c["utterance_id"]) for c in citations if c.get("utterance_id") is not None
    }
    llm_engine = "extractive"
    answer_text = ""
    if use_llm and not _is_fake_mode():
        evidence_block = "\n".join(
            f"[#{c['utterance_id']}] ({c['meeting_title']} · {c['speaker']}) {c['text']}"
            for c in citations
        )
        sys_p = (
            "당신은 근거 기반 회의 검색 도우미입니다. "
            "반드시 제공된 발언([#ID]) 내용만 사용해 2~3문장으로 간결하게 한국어로 답하고, "
            "답변 끝에 반드시 참조한 [#ID]를 적으세요. "
            "제공된 발언에 질문의 답이 없으면 grounded=false 로 답하고 추측하지 마세요. "
            '형식: {"grounded": true, "answer": "... [#1]"}'
        )
        parsed = _generate_qwen_json(
            sys_p, f"질문: {question}\n\n검색된 회의 근거:\n{evidence_block}", max_new_tokens=300
        )
        if parsed:
            if parsed.get("grounded") is False:
                return {
                    "question": question,
                    "grounded": False,
                    "answer": "질문과 직접 일치하는 회의 발언 근거를 찾지 못했습니다.",
                    "citations": [],
                    "embedding_engine": eng.effective_engine,
                    "llm_engine": _DEFAULT_LLM_MODEL,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                }
            cand_ans = str(parsed.get("answer") or "").strip()
            if cand_ans and any(cue in cand_ans for cue in _REFUSAL_CUES):
                return {
                    "question": question,
                    "grounded": False,
                    "answer": cand_ans,
                    "citations": [],
                    "embedding_engine": eng.effective_engine,
                    "llm_engine": _DEFAULT_LLM_MODEL,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                }
            cited_in_text = {int(m) for m in _CITATION_REF_RE.findall(cand_ans)} & valid_cite_ids
            if cand_ans and cited_in_text:
                answer_text = cand_ans
                llm_engine = _DEFAULT_LLM_MODEL
            elif cand_ans and citations[0]["similarity"] >= 0.60:
                # 근거 유사도가 높은데 LLM 이 [#ID] 접미사만 누락한 경우 상위 근거 ID 를 부착
                answer_text = f"{cand_ans} [#{citations[0]['utterance_id']}]"
                llm_engine = _DEFAULT_LLM_MODEL

    if not answer_text:
        top = citations[0]
        extra = f" 외 관련 발언 {len(citations) - 1}건" if len(citations) > 1 else ""
        answer_text = (
            f"관련 근거([#{top['utterance_id']}], 관련도 {top['similarity']:.0%})에 따르면 "
            f'{top["speaker"]}님이 "{top["text"]}"라고 발언했습니다{extra}.'
        )

    return {
        "question": question,
        "grounded": True,
        "answer": answer_text,
        "citations": citations,
        "embedding_engine": eng.effective_engine,
        "llm_engine": llm_engine,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
    }


def _truncate_text(text: str, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def build_pre_meeting_brief(
    *,
    project_name: str,
    unresolved_issues: list[dict[str, Any]],
    next_agenda: list[dict[str, Any]],
    overdue_tasks: list[dict[str, Any]],
    upcoming_tasks: list[dict[str, Any]] | None = None,
    use_llm: bool = False,
) -> dict[str, Any]:
    """회의 전 30초 브리핑 생성 (DB 사실 기반, 사람 평가·판정 절대 금지)."""
    t0 = time.perf_counter()
    upcoming = upcoming_tasks or []
    bullets: list[dict[str, Any]] = []

    if overdue_tasks:
        titles = ", ".join(_truncate_text(t.get("title", ""), 36) for t in overdue_tasks[:3])
        extra = f" 외 {len(overdue_tasks) - 3}건" if len(overdue_tasks) > 3 else ""
        bullets.append(
            {
                "category": "overdue",
                "label": f"기한 경과 업무 {len(overdue_tasks)}건 점검",
                "detail": f"{titles}{extra}의 진행 상태와 일정을 먼저 확인하세요.",
                "task_ids": [t.get("id") for t in overdue_tasks[:5] if t.get("id") is not None],
            }
        )

    if unresolved_issues:
        first_issues = " / ".join(
            _truncate_text(x.get("text", ""), 52) for x in unresolved_issues[:2]
        )
        bullets.append(
            {
                "category": "unresolved",
                "label": f"이전 회의 미해결 쟁점 {len(unresolved_issues)}건",
                "detail": first_issues,
                "meeting_ids": list(
                    dict.fromkeys(
                        x.get("meeting_id")
                        for x in unresolved_issues
                        if x.get("meeting_id") is not None
                    )
                ),
            }
        )

    if next_agenda:
        first_agenda = " / ".join(_truncate_text(x.get("text", ""), 52) for x in next_agenda[:3])
        bullets.append(
            {
                "category": "agenda",
                "label": f"예정 안건 {len(next_agenda)}건",
                "detail": first_agenda,
                "meeting_ids": list(
                    dict.fromkeys(
                        x.get("meeting_id")
                        for x in next_agenda
                        if x.get("meeting_id") is not None
                    )
                ),
            }
        )

    if upcoming and len(bullets) < 3:
        titles = ", ".join(_truncate_text(t.get("title", ""), 36) for t in upcoming[:3])
        bullets.append(
            {
                "category": "upcoming",
                "label": f"48시간 내 마감 예정 {len(upcoming)}건",
                "detail": titles,
                "task_ids": [t.get("id") for t in upcoming[:5] if t.get("id") is not None],
            }
        )

    headline = (
        f"{project_name} 회의 전 확인 항목 {len(bullets)}건"
        if bullets
        else f"{project_name}: 이전 미해결 쟁점이나 지연 업무가 없습니다."
    )
    engine_name = "fact-grounded-synthesizer"

    if use_llm and bullets and not _is_fake_mode():
        facts = json.dumps(
            {
                "project": project_name,
                "overdue_tasks": overdue_tasks[:5],
                "unresolved_issues": unresolved_issues[:5],
                "next_agenda": next_agenda[:5],
            },
            ensure_ascii=False,
        )
        parsed = _generate_qwen_json(
            "주어진 사실 데이터만 요약해 팀 회의 시작 전 1문장 한국어 브리핑을 작성하세요. "
            '사람을 평가하지 마세요. JSON: {"headline": "..."}',
            facts,
            max_new_tokens=160,
        )
        if parsed and str(parsed.get("headline", "")).strip():
            headline = str(parsed["headline"]).strip()
            engine_name = _DEFAULT_LLM_MODEL

    return {
        "project_name": project_name,
        "headline": headline,
        "bullets": bullets,
        "counts": {
            "overdue_tasks": len(overdue_tasks),
            "unresolved_issues": len(unresolved_issues),
            "next_agenda": len(next_agenda),
            "upcoming_tasks": len(upcoming),
        },
        "engine": engine_name,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
    }


def draft_task_from_chat(
    message_text: str,
    *,
    existing_tasks: list[dict[str, Any]] | None = None,
    member_names: list[str] | None = None,
    today: date | None = None,
    embedding_engine: EmbeddingEngine | None = None,
) -> dict[str, Any]:
    """채팅 메시지 → 칸반 업무 초안 자동 채우기 + 기존 업무 중복 경고 (자동 확정 금지)."""
    t0 = time.perf_counter()
    raw = message_text.strip()
    due_date = parse_korean_due_date(raw, today=today)

    # 1) 담당자 힌트 추출 (@멘션 우선, 공백 포함 팀원명 '@발언자 1'도 온전히 매칭)
    assignee_hint: str | None = None
    matched_mention_span: str | None = None
    if member_names:
        sorted_names = sorted(
            (n.strip() for n in member_names if n and n.strip()),
            key=len,
            reverse=True,
        )
        for name in sorted_names:
            at_pat = re.search(
                rf"@{re.escape(name)}(?=$|[\s,.!?~]|님|씨|께서|에게|한테|이|가|은|는|을|를)",
                raw,
            )
            if at_pat:
                assignee_hint = name
                matched_mention_span = at_pat.group(0)
                break
    if assignee_hint is None:
        mention_match = re.search(r"@([가-힣a-zA-Z0-9_]+)", raw)
        if mention_match:
            assignee_hint = mention_match.group(1)
            matched_mention_span = mention_match.group(0)
        elif member_names:
            for name in sorted(
                (n.strip() for n in member_names if n and n.strip()), key=len, reverse=True
            ):
                if name in raw:
                    assignee_hint = name
                    break

    # 2) 깔끔한 업무 제목 정리 (멘션·이름+호칭+조사·기한·구어체 어미 동반 제거)
    title = raw
    if matched_mention_span:
        title = re.sub(
            rf"{re.escape(matched_mention_span)}(?:\s*(?:님|씨))?"
            r"(?:께서|에게|한테|이|가|은|는|을|를)?\s*",
            "",
            title,
            count=1,
        )
    title = re.sub(
        r"@[가-힣a-zA-Z0-9_]+(?:\s*(?:님|씨))?(?:께서|에게|한테|이|가|은|는|을|를)?\s*",
        "",
        title,
    )
    if assignee_hint:
        title = re.sub(
            rf"{re.escape(assignee_hint)}(?:\s*(?:님|씨))?(?:께서|에게|한테|이|가|은|는|을|를)?\s*",
            "",
            title,
            count=1,
        )
    title = re.sub(
        r"(?:오늘|내일|모레|이번\s*주|다음\s*주)?\s*(?:[월화수목금토일]요일|\d{1,2}\s*월\s*\d{1,2}\s*일)?까지\s*",
        "",
        title,
    )
    title = re.sub(
        r"(?:마무리해\s*주세요|부탁드려요|부탁드립니다|부탁해요|해\s*주세요|해주세요|"
        r"맡아\s*주세요|진행해\s*주세요|하겠습니다|할게요)[.!?~]*$",
        "",
        title,
    ).strip()
    title = " ".join(title.split())
    if not title:
        title = raw
    title = title[:100]

    # 3) 기존 칸반 업무 시맨틱 중복 탐지 (완료 업무 제외)
    similar_tasks: list[dict[str, Any]] = []
    eng = embedding_engine or EmbeddingEngine()
    if existing_tasks and title:
        corpus = [
            (f"{t.get('title', '')} {t.get('description', '')}".strip(), t)
            for t in existing_tasks
            if str(t.get("title", "")).strip() and str(t.get("status", "")).lower() != "done"
        ]
        hits = semantic_search(title, corpus, engine=eng, top_k=3, min_score=0.45)
        for h in hits:
            similar_tasks.append(
                {
                    "task_id": h.metadata.get("id"),
                    "title": h.metadata.get("title", ""),
                    "status": h.metadata.get("status", ""),
                    "similarity": h.score,
                }
            )

    has_dup = any(t["similarity"] >= 0.65 for t in similar_tasks)
    # QA-13.5 & P1-04: 음식·식사·인사 등 비업무 잡담("오늘 점심 뭐 드실래요?", "짜장면 시켜줘") 감지
    casual_chatter_re = re.compile(
        r"(짜장면|짬뽕|치킨|피자|떡볶이|파스타|커피|배고파|점심\s*뭐|저녁\s*뭐|"
        r"뭐\s*(?:먹을|드실|먹지)|식사\s*뭐|야식|간식|맛있|ㅋㅋ|ㅎㅎ|안녕하세|반가워|날씨|주말에\s*뭐)"
    )
    work_action_re = re.compile(
        r"(점검|작성|준비|수정|정리|발표|테스트|배포|제출|리허설|디자인|번역|개발|"
        r"보고|회의|자료|포스터|문서|인쇄|일정|예산|검토|공유|구현|마무리|업무|칸반|발주|예약)"
    )
    is_likely_task = True
    non_task_note: str | None = None
    if (
        not assignee_hint
        and not has_dup
        and casual_chatter_re.search(raw)
        and not work_action_re.search(raw)
    ):
        is_likely_task = False
        due_date = None
        non_task_note = (
            "업무 요청이 아닌 일상 대화로 보입니다 (할 일 등록 비추천). "
            "실제 팀 앱에서는 초안을 확인한 뒤 등록 여부를 직접 선택합니다."
        )

    return {
        "suggested_title": title,
        "suggested_due_date": due_date,
        "suggested_assignee_hint": assignee_hint,
        "similar_existing_tasks": similar_tasks,
        "has_duplicate_warning": has_dup,
        "is_likely_task": is_likely_task,
        "non_task_note": non_task_note,
        "embedding_engine": eng.effective_engine,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
    }
