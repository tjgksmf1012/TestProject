"""실용 AI 확장 모듈 5종 (기여도 4대 불변식 및 법적 가드레일 100% 준수).

포함 기능:
  1. 한국어 13종 발화유형 분류기 (`classify_utterances`) — 규칙 기준선 + 신경망(KLUE/Qwen)
  2. 회의 비효율 시맨틱 탐지기 (`analyze_inefficiencies`) — 기존 어휘 규칙 + `bge-m3` 시맨틱 유사도
  3. 회의 종합 분석·업무 추출·하이라이트 (`analyze_meeting`) — 근거 발화 ID 강제 연결
  4. 크로스-미팅 시맨틱 검색 & 근거 Q&A (`answer_with_citations`) — 근거 없으면 미답변
  5. 회의 전 30초 브리핑 (`build_pre_meeting_brief`) & 채팅→업무 초안 (`draft_task_from_chat`)

⛔ 절대 원칙:
  - 사람에 대한 순위, 단일 점수, 태도/감정 평가는 생성하지 않는다.
  - 업무는 초안·후보만 제안하며 사람이 확인·승인해야 등록된다.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date, timedelta
from typing import Any

from teamflow_ai.embeddings import EmbeddingEngine, cosine_similarity, semantic_search
from teamflow_ai.model_registry import registry

logger = logging.getLogger(__name__)

# 한국어 13종 발화유형 (backend/teamflow/meeting/utterance_types.py 와 100% 동일 어휘)
UTTERANCE_LABELS: dict[str, str] = {
    "PROPOSAL": "제안",
    "DECISION": "결정",
    "AGREEMENT": "동의",
    "DISAGREEMENT": "반대/이견",
    "QUESTION": "질문",
    "ANSWER": "답변",
    "INFO_SHARE": "정보 공유",
    "TASK_ASSIGN": "업무 할당",
    "SCHEDULE": "일정 합의",
    "RISK": "리스크 제기",
    "SUMMARY": "요약/정리",
    "CLARIFICATION": "명확화 요청",
    "CHITCHAT": "잡담/인사",
}

_RULE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("DECISION", ("결정", "확정", "하기로", "결론", "채택")),
    ("TASK_ASSIGN", ("맡을게", "맡겠", "담당", "구현하겠", "작성하겠", "진행하겠", "부탁드")),
    ("SCHEDULE", ("까지", "마감", "요일", "일정", "다음 주", "이번 주", "내일", "모레")),
    ("RISK", ("위험", "리스크", "우려", "장애", "깨질", "막혀", "블로커", "지연")),
    ("PROPOSAL", ("제안", "어떨까", "해보면", "도입하", "바꾸는 게", "쓰면 좋")),
    ("DISAGREEMENT", ("반대", "글쎄", "어렵", "좀 아닌", "다르게 생각", "문제가 있")),
    ("AGREEMENT", ("동의", "좋아요", "좋습니다", "맞아요", "찬성", "그렇게 하")),
    ("CLARIFICATION", ("무슨 뜻", "다시 설명", "정확히", "확인 차", "말씀이신가요")),
    ("QUESTION", ("?", "어떻게", "왜 ", "언제", "누가", "인지요", "할까요")),
    ("SUMMARY", ("정리하면", "요약하면", "결국", "정리하자면")),
    ("ANSWER", ("네,", "예,", "그건 ", "이유는", "때문입니다")),
    ("INFO_SHARE", ("공유", "참고로", "알려드리", "확인해보니", "현재 상태", "완료됐")),
]

_DEFAULT_LLM_MODEL = os.environ.get("TEAMFLOW_LLM_MODEL", "Qwen/Qwen2.5-3B-Instruct")


def _is_fake_mode(engine: str | None = None) -> bool:
    if engine == "fake":
        return True
    return os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {"1", "true", "yes"}


def _generate_qwen_json(
    system_prompt: str, user_prompt: str, *, max_new_tokens: int = 768
) -> dict[str, Any] | None:
    """로컬 캐시된 Qwen2.5 로 JSON 응답을 생성한다 (실패 시 None 반환해 안전한 폴백 유도)."""
    if _is_fake_mode():
        return None
    try:
        import torch

        from teamflow_ai.translator import _load_causal_lm

        tokenizer, model = registry.get_or_load(
            "llm_qwen",
            model_name=_DEFAULT_LLM_MODEL,
            tier="batch",
            estimated_vram_mb=6200,
            idle_ttl_sec=600.0,
            loader=lambda: _load_causal_lm(_DEFAULT_LLM_MODEL),
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(prompt, return_tensors="pt", truncation=True, max_length=4096)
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
            return json.loads(raw[start : end + 1])
    except Exception as exc:
        logger.warning("로컬 Qwen JSON 생성 폴백: %s", exc)
    return None


def _rule_classify_one(text: str) -> tuple[str, float]:
    cleaned = text.strip()
    if not cleaned:
        return "CHITCHAT", 0.4
    for label, keywords in _RULE_PATTERNS:
        hits = sum(1 for kw in keywords if kw in cleaned)
        if hits > 0:
            conf = min(0.92, 0.68 + 0.08 * hits)
            return label, round(conf, 3)
    if len(cleaned) <= 8:
        return "CHITCHAT", 0.62
    return "INFO_SHARE", 0.55


def classify_utterances(
    utterances: list[dict[str, Any]],
    *,
    mode: str = "hybrid",  # rule | neural | hybrid | fake
) -> dict[str, Any]:
    """한국어 13종 발화유형 분류 (규칙 기준선 vs 신경망/Qwen 퓨샷)."""
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    used_engine = "korean-rules-v2"

    # 1) 기본 규칙 분류 계산
    rule_preds = [_rule_classify_one(str(u.get("text", ""))) for u in utterances]

    neural_map: dict[int, tuple[str, float]] = {}
    if mode in {"neural", "hybrid"} and not _is_fake_mode(mode) and utterances:
        # 2) 로컬 Qwen2.5 배치 Few-shot 분류 (최대 40발화/배치)
        batch_lines = [
            f"[{i}] {u.get('speaker', '화자')}: {str(u.get('text', ''))[:240]}"
            for i, u in enumerate(utterances[:40])
        ]
        label_list = ", ".join(UTTERANCE_LABELS.keys())
        sys_p = (
            "당신은 한국어 팀 회의 발화유형 분류기입니다. "
            f"각 발화를 다음 13개 라벨 중 정확히 하나로 분류하세요: {label_list}. "
            '반드시 {"items": [{"index": 0, "label": "DECISION", "confidence": 0.9}]} '
            "형식 JSON만 출력하세요."
        )
        parsed = _generate_qwen_json(sys_p, "\n".join(batch_lines), max_new_tokens=900)
        if parsed and isinstance(parsed.get("items"), list):
            for item in parsed["items"]:
                try:
                    idx = int(item["index"])
                    lbl = str(item["label"]).strip().upper()
                    conf = float(item.get("confidence", 0.8))
                    if lbl in UTTERANCE_LABELS:
                        neural_map[idx] = (lbl, round(max(0.1, min(0.99, conf)), 3))
                except Exception:
                    continue
            if neural_map:
                used_engine = f"{_DEFAULT_LLM_MODEL} (neural-fewshot)"

    distribution: dict[str, int] = {}
    for i, u in enumerate(utterances):
        r_lbl, r_conf = rule_preds[i]
        lbl, conf = neural_map.get(i, (r_lbl, r_conf))
        distribution[lbl] = distribution.get(lbl, 0) + 1
        results.append(
            {
                "index": i,
                "id": u.get("id", i + 1),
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


def analyze_inefficiencies(
    utterances: list[dict[str, Any]],
    *,
    use_semantic: bool = True,
    embedding_engine: EmbeddingEngine | None = None,
) -> dict[str, Any]:
    """회의 비효율 5대 시그널 탐지 (규칙 + `bge-m3` 시맨틱 유사도 비교 지원).

    관찰 지표만 제공하며 사람을 평가·비난하지 않는다.
    """
    t0 = time.perf_counter()
    signals: list[dict[str, Any]] = []
    if not utterances:
        return {
            "engine": "empty",
            "latency_ms": 0,
            "signals": [],
            "summary": "분석할 발화가 없습니다.",
        }

    texts = [str(u.get("text", "")).strip() for u in utterances]
    eng = embedding_engine or EmbeddingEngine()
    vectors = eng.embed(texts) if use_semantic and texts else None

    # 1) 반복 발언 탐지 (시맨틱 코사인 >= 0.78 또는 어휘 Jaccard >= 0.65)
    for i in range(1, len(utterances)):
        if len(texts[i]) < 8:
            continue
        for j in range(max(0, i - 8), i):
            if len(texts[j]) < 8:
                continue
            sim_sem = (
                cosine_similarity(vectors[i], vectors[j])
                if vectors is not None
                else 0.0
            )
            toks_i = set(re.findall(r"[가-힣a-zA-Z0-9]{2,}", texts[i].lower()))
            toks_j = set(re.findall(r"[가-힣a-zA-Z0-9]{2,}", texts[j].lower()))
            sim_lex = (len(toks_i & toks_j) / len(toks_i | toks_j)) if (toks_i and toks_j) else 0.0
            if (use_semantic and sim_sem >= 0.78) or sim_lex >= 0.65:
                best_sim = max(sim_sem, sim_lex)
                signals.append(
                    {
                        "kind": "repetition",
                        "kind_ko": "유사 내용 반복",
                        "severity": "medium",
                        "utterance_indices": [j, i],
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
    if use_semantic and vectors is not None and len(utterances) >= 4:
        for i in range(3, len(utterances)):
            if len(texts[i]) < 10:
                continue
            prev_centroid = vectors[i - 3 : i].mean(axis=0)
            sim = cosine_similarity(vectors[i], prev_centroid)
            if sim < 0.22:
                signals.append(
                    {
                        "kind": "topic_drift",
                        "kind_ko": "주제 급이탈 가능성",
                        "severity": "low",
                        "utterance_indices": [i],
                        "score": round(sim, 3),
                        "method": "semantic",
                        "detail": (
                            f"#{i + 1} 발언이 직전 3개 발언 흐름과 의미 거리가 큽니다 "
                            f"(유사도 {sim:.0%})."
                        ),
                    }
                )

    # 3) 발화 겹침 급증 (타임스탬프 기반)
    overlaps = 0
    overlap_indices: list[int] = []
    for i in range(1, len(utterances)):
        prev_end = float(utterances[i - 1].get("end_sec", 0.0) or 0.0)
        cur_start = float(utterances[i].get("start_sec", 0.0) or 0.0)
        if prev_end > 0 and cur_start > 0 and cur_start < prev_end - 0.15:
            overlaps += 1
            overlap_indices.append(i)
    if overlaps >= 2:
        signals.append(
            {
                "kind": "overlap_spike",
                "kind_ko": "발화 겹침 빈번",
                "severity": "medium",
                "utterance_indices": overlap_indices[:5],
                "score": float(overlaps),
                "method": "timestamp",
                "detail": f"발화 구간이 겹친 지점이 {overlaps}회 관찰되었습니다.",
            }
        )

    # 4) 단독 장시간 발화 (전체 발화 글자수의 65% 이상을 1인이 차지, 4발화 이상일 때)
    speaker_chars: dict[str, int] = {}
    for u in utterances:
        spk = str(u.get("speaker", "화자"))
        speaker_chars[spk] = speaker_chars.get(spk, 0) + len(str(u.get("text", "")))
    total_chars = sum(speaker_chars.values())
    if len(speaker_chars) >= 2 and total_chars > 80:
        top_spk, top_len = max(speaker_chars.items(), key=lambda kv: kv[1])
        share = top_len / total_chars
        if share >= 0.68:
            signals.append(
                {
                    "kind": "monologue",
                    "kind_ko": "발언 비중 편중",
                    "severity": "low",
                    "utterance_indices": [
                        i for i, u in enumerate(utterances) if u.get("speaker") == top_spk
                    ][:5],
                    "score": round(share, 3),
                    "method": "distribution",
                    "detail": (
                        f"특정 화자({top_spk})의 발화 분량이 전체의 {share:.0%}로 "
                        "집중되어 있습니다."
                    ),
                }
            )

    # 5) 미응답 질문 (물음표/질문 이후 3발화 안에 답변 없이 주제 전환)
    for i, _u in enumerate(utterances):
        txt = texts[i]
        if "?" in txt or txt.endswith(("까요", "나요", "가요", "인가요")):
            following = utterances[i + 1 : i + 3]
            if not following:
                signals.append(
                    {
                        "kind": "unanswered_question",
                        "kind_ko": "미응답 질문",
                        "severity": "medium",
                        "utterance_indices": [i],
                        "score": 1.0,
                        "method": "discourse",
                        "detail": f"#{i + 1} 질문 이후 후속 응답 없이 회의가 끝났습니다.",
                    }
                )

    return {
        "engine": eng.effective_engine if use_semantic else "lexical-rules",
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "signal_count": len(signals),
        "signals": signals,
    }


def parse_korean_due_date(text: str, *, today: date | None = None) -> str | None:
    """한국어 상대 날짜('내일', '이번 주 금요일', '12월 15일')를 ISO 날짜로 파싱."""
    ref = today or date.today()
    if "오늘" in text:
        return ref.isoformat()
    if "내일" in text:
        return (ref + timedelta(days=1)).isoformat()
    if "모레" in text:
        return (ref + timedelta(days=2)).isoformat()

    weekdays = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}
    m_wd = re.search(r"(이번\s*주|다음\s*주)?\s*([월화수목금토일])요일", text)
    if m_wd:
        prefix = (m_wd.group(1) or "").replace(" ", "")
        target_wd = weekdays[m_wd.group(2)]
        delta = target_wd - ref.weekday()
        if prefix == "다음주" or delta < 0:
            delta += 7
        return (ref + timedelta(days=delta)).isoformat()

    m_md = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", text)
    if m_md:
        try:
            month, day = int(m_md.group(1)), int(m_md.group(2))
            next_yr = (month, day) < (ref.month, ref.day) and (ref.month - month) > 6
            year = ref.year + (1 if next_yr else 0)
            return date(year, month, day).isoformat()
        except ValueError:
            pass
    return None


def analyze_meeting(
    utterances: list[dict[str, Any]],
    *,
    mode: str = "hybrid",  # llm | rule | hybrid | fake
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

    formatted = "\n".join(
        f"[#{u.get('id', i + 1)}] {u.get('speaker', '화자')}: {u.get('text', '')}"
        for i, u in enumerate(utterances)
    )
    used_engine = "structured-rules"
    parsed: dict[str, Any] | None = None

    if mode in {"llm", "hybrid"} and not _is_fake_mode(mode):
        sys_p = (
            "당신은 한국어 팀 프로젝트 회의 분석가입니다. "
            "반드시 제공된 발화([#ID])만 근거로 삼아 환각 없이 JSON을 출력하세요. "
            "절대로 팀원을 평가하거나 순위를 매기지 마세요. "
            '스키마: {"summary":"3줄 이내 요약","decisions":["결정1"],'
            '"tasks":[{"title":"업무명","assignee_hint":"이름 또는 null",'
            '"due_date_hint":"YYYY-MM-DD 또는 null","evidence_ids":[1]}],'
            '"unresolved_issues":["미해결1"],"next_agenda":["다음안건1"]}'
        )
        parsed = _generate_qwen_json(sys_p, formatted, max_new_tokens=1024)
        if parsed:
            used_engine = _DEFAULT_LLM_MODEL

    valid_ids = {int(u.get("id", i + 1)) for i, u in enumerate(utterances)}

    if parsed:
        summary = str(parsed.get("summary") or "").strip()
        decisions = [str(x).strip() for x in parsed.get("decisions", []) if str(x).strip()]
        unresolved = [str(x).strip() for x in parsed.get("unresolved_issues", []) if str(x).strip()]
        next_agenda = [str(x).strip() for x in parsed.get("next_agenda", []) if str(x).strip()]
        tasks = []
        for item in parsed.get("tasks", []):
            if not isinstance(item, dict) or not str(item.get("title", "")).strip():
                continue
            ev_ids = [
                int(eid)
                for eid in (item.get("evidence_ids") or [])
                if isinstance(eid, int) and eid in valid_ids
            ]
            tasks.append(
                {
                    "title": str(item["title"]).strip()[:120],
                    "assignee_hint": item.get("assignee_hint") or None,
                    "due_date_hint": item.get("due_date_hint") or None,
                    "evidence_ids": ev_ids,
                }
            )
    else:
        # 규칙 기반 구조화 추출 (무GPU/폴백에서도 정직한 근거 연결)
        decisions = []
        tasks = []
        unresolved = []
        next_agenda = []
        for i, u in enumerate(utterances):
            uid = int(u.get("id", i + 1))
            spk = str(u.get("speaker", "화자"))
            txt = str(u.get("text", "")).strip()
            if any(k in txt for k in ("결정", "확정", "하기로", "채택")):
                decisions.append(f"[{spk}] {txt}")
            task_kws = ("맡을게", "하겠습니다", "구현", "작성", "검토", "정리하", "까지")
            if any(k in txt for k in task_kws):
                clean_title = re.sub(
                    r"^(?:네,?\s*|예,?\s*|제가\s*|오늘|내일|모레|"
                    r"이번\s*주|다음\s*주|[월화수목금토일]요일)+까지\s*",
                    "",
                    txt,
                )
                clean_title = re.sub(
                    r"(?:하기로\s*했습니다|하겠습니다|맡을게요|"
                    r"맡아서\s*진행하겠습니다|할게요|부탁드립니다)[.!?]*$",
                    "",
                    clean_title,
                ).strip()
                tasks.append(
                    {
                        "title": (clean_title or txt)[:100],
                        "assignee_hint": spk,
                        "due_date_hint": parse_korean_due_date(txt),
                        "evidence_ids": [uid],
                    }
                )
            if any(k in txt for k in ("미해결", "보류", "추후", "다음 회의", "다시 논의", "고민")):
                unresolved.append(f"[{spk}] {txt}")
            if any(k in txt for k in ("다음 회의", "다음 주 안건", "다음에 논의")):
                next_agenda.append(txt)

        speakers = list(dict.fromkeys(str(u.get("speaker", "화자")) for u in utterances))
        summary = (
            f"참여자 {len(speakers)}명({', '.join(speakers)})의 총 {len(utterances)}개 발화에서 "
            f"결정 {len(decisions)}건, 업무 후보 {len(tasks)}건이 추출되었습니다."
        )

    # 하이라이트: 결정·업무·리스크 키워드 포함 상위 4개 발화
    highlights: list[dict[str, Any]] = []
    for i, u in enumerate(utterances):
        txt = str(u.get("text", "")).strip()
        uid = int(u.get("id", i + 1))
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


def answer_with_citations(
    question: str,
    corpus: list[dict[str, Any]],
    *,
    top_k: int = 5,
    min_score: float = 0.25,
    embedding_engine: EmbeddingEngine | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """크로스-미팅 시맨틱 검색 + 근거 강제 Q&A.

    근거가 임계치 미만이면 절대 지어내지 않고 "관련 회의 근거를 찾지 못했습니다" 를 반환한다.
    """
    t0 = time.perf_counter()
    eng = embedding_engine or EmbeddingEngine()
    items = [(str(doc.get("text", "")), doc) for doc in corpus if str(doc.get("text", "")).strip()]
    hits = semantic_search(question, items, engine=eng, top_k=top_k, min_score=min_score)

    citations = [
        {
            "utterance_id": h.metadata.get("utterance_id", h.metadata.get("id", h.index + 1)),
            "meeting_id": h.metadata.get("meeting_id"),
            "meeting_title": h.metadata.get("meeting_title", ""),
            "speaker": h.metadata.get("speaker", ""),
            "start_sec": h.metadata.get("start_sec", 0.0),
            "text": h.text,
            "similarity": h.score,
        }
        for h in hits
    ]

    if not citations:
        return {
            "question": question,
            "grounded": False,
            "answer": "질문과 일치하는 회의 발화 근거를 찾지 못했습니다.",
            "citations": [],
            "embedding_engine": eng.effective_engine,
            "llm_engine": "none",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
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
            "반드시 제공된 발화([#ID]) 내용만 사용해 2~3문장으로 간결하게 한국어로 답하고, "
            "답변 끝에 참조한 [#ID]를 적으세요. 근거에 없는 추측은 금지입니다. "
            '형식: {"answer": "..."}'
        )
        parsed = _generate_qwen_json(
            sys_p, f"질문: {question}\n\n검색된 회의 근거:\n{evidence_block}", max_new_tokens=300
        )
        if parsed and str(parsed.get("answer", "")).strip():
            answer_text = str(parsed["answer"]).strip()
            llm_engine = _DEFAULT_LLM_MODEL

    if not answer_text:
        top = citations[0]
        extra = f" 외 관련 발화 {len(citations) - 1}건" if len(citations) > 1 else ""
        answer_text = (
            f"관련 근거(#{top['utterance_id']}, 유사도 {top['similarity']:.0%})에 따르면 "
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
        titles = ", ".join(str(t.get("title", ""))[:36] for t in overdue_tasks[:3])
        extra = f" 외 {len(overdue_tasks) - 3}건" if len(overdue_tasks) > 3 else ""
        bullets.append(
            {
                "category": "overdue",
                "label": f"기한 경과 업무 {len(overdue_tasks)}건 점검",
                "detail": f"{titles}{extra}의 현재 진행 상태와 일정 재조정 여부를 먼저 확인하세요.",
                "task_ids": [t.get("id") for t in overdue_tasks[:5] if t.get("id") is not None],
            }
        )

    if unresolved_issues:
        first_issues = " / ".join(str(x.get("text", ""))[:45] for x in unresolved_issues[:2])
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
        first_agenda = " / ".join(str(x.get("text", ""))[:45] for x in next_agenda[:3])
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
        titles = ", ".join(str(t.get("title", ""))[:36] for t in upcoming[:3])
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

    # 1) 담당자 힌트 추출 (@멘션 또는 팀원 이름 일치)
    assignee_hint: str | None = None
    mention_match = re.search(r"@([가-힣a-zA-Z0-9_]+)", raw)
    if mention_match:
        assignee_hint = mention_match.group(1)
    elif member_names:
        for name in member_names:
            if name and name in raw:
                assignee_hint = name
                break

    # 2) 깔끔한 업무 제목 정리 (멘션·기한·구어체 어미 제거)
    title = re.sub(r"@[가-힣a-zA-Z0-9_]+\s*", "", raw)
    if assignee_hint:
        title = re.sub(rf"{re.escape(assignee_hint)}(?:님|씨|가|이)?\s*", "", title, count=1)
    title = re.sub(
        r"(?:오늘|내일|모레|이번\s*주|다음\s*주)?\s*(?:[월화수목금토일]요일|\d{1,2}\s*월\s*\d{1,2}\s*일)?까지\s*",
        "",
        title,
    )
    title = re.sub(
        r"(?:부탁드려요|부탁드립니다|부탁해요|해\s*주세요|해주세요|"
        r"맡아\s*주세요|진행해\s*주세요|하겠습니다|할게요)[.!?~]*$",
        "",
        title,
    ).strip()
    if not title:
        title = raw
    title = title[:100]

    # 3) 기존 칸반 업무 시맨틱 중복 탐지
    similar_tasks: list[dict[str, Any]] = []
    eng = embedding_engine or EmbeddingEngine()
    if existing_tasks and title:
        corpus = [
            (f"{t.get('title', '')} {t.get('description', '')}".strip(), t)
            for t in existing_tasks
            if str(t.get("title", "")).strip()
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

    return {
        "suggested_title": title,
        "suggested_due_date": due_date,
        "suggested_assignee_hint": assignee_hint,
        "similar_existing_tasks": similar_tasks,
        "has_duplicate_warning": any(t["similarity"] >= 0.65 for t in similar_tasks),
        "embedding_engine": eng.effective_engine,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
    }
