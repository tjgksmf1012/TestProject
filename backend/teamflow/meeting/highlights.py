"""회의 핵심 구간 선별 (요구사항 정의서 §12 `AI-REVIEW-009`).

## ⚠️ 판정이 아니라 **선별**입니다

`docs/20` §12 의 결정 그대로, 이 모듈은 회의를 평가하거나 점수를 매기지 않고
다시 들어 볼 만한 핵심 구간(결정 · 업무 도출 · 제안 후 합의)만 시간 순으로
추립니다.

## ⚠️ 불변식 준수

1. **화자 이름·ID 를 입력받지 않습니다.** 사람별 순위나 "핵심 발언자" 표가
   생길 수 없는 구조로 만듭니다.
2. **근거 없는 구간은 만들지 않습니다.** 회의 발화에 존재하는 `evidence` 가
   최소 1건 이상 있어야 선별되며, 시각은 해당 발화 구간에서 그대로 계산합니다.
3. **시간 순으로만 돌려줍니다.** 중요도 점수 순이나 사람 순 정렬을 하지 않습니다.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: 한 회의에서 선별하는 최대 핵심 구간 수.
MAX_HIGHLIGHTS = 5

#: 제안 뒤 합의·보완으로 이어졌다고 볼 최대 시간 간격 (90초).
CONSENSUS_GAP_MS = 90 * 1000

#: 제안과 합의 사이에 끼어들 수 있는 최대 발화 수.
CONSENSUS_MAX_STEP = 3

#: 종류 → 한국어 이름표. 서버가 글자를 내려보내 화면 사본을 만들지 않습니다.
HIGHLIGHT_LABEL: dict[str, str] = {
    "decision": "결정",
    "task": "업무 도출",
    "consensus": "제안·합의",
}

_KIND_PRIORITY: dict[str, int] = {
    "decision": 0,
    "task": 1,
    "consensus": 2,
}


@dataclass(frozen=True, slots=True)
class UtteranceBrief:
    """선별기가 보는 발화 한 줄. 화자 정보는 의도적으로 받지 않습니다."""

    id: int
    start_ms: int
    end_ms: int
    text: str
    label: str | None = None


@dataclass(frozen=True, slots=True)
class DecisionBrief:
    id: int
    content: str
    evidence: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CandidateBrief:
    id: int
    title: str
    evidence: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Highlight:
    """다시 볼 핵심 구간 하나."""

    kind: str
    label: str
    summary: str
    start_ms: int
    end_ms: int
    evidence: list[int]


def _resolve_span(
    evidence_ids: list[int], spans: dict[int, tuple[int, int]]
) -> tuple[list[int], int, int] | None:
    valid = list(dict.fromkeys(uid for uid in evidence_ids if uid in spans))
    if not valid:
        return None
    start_ms = min(spans[uid][0] for uid in valid)
    end_ms = max(spans[uid][1] for uid in valid)
    return valid, start_ms, end_ms


def _overlap_ratio(a: set[int], b: set[int]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def select_highlights(
    utterances: list[UtteranceBrief],
    decisions: list[DecisionBrief],
    candidates: list[CandidateBrief],
    *,
    limit: int = MAX_HIGHLIGHTS,
) -> list[Highlight]:
    """결정 · 업무 도출 · 제안 후 합의 구간을 시간 순으로 선별한다."""
    if not utterances or limit <= 0:
        return []

    ordered = sorted(utterances, key=lambda u: (u.start_ms, u.id))
    spans: dict[int, tuple[int, int]] = {
        u.id: (min(u.start_ms, u.end_ms), max(u.start_ms, u.end_ms)) for u in ordered
    }

    pool: list[Highlight] = []

    # 1) 회의 결정 구간
    for decision in decisions:
        summary = (decision.content or "").strip()
        if not summary:
            continue
        resolved = _resolve_span(decision.evidence, spans)
        if resolved is None:
            continue
        valid, start_ms, end_ms = resolved
        pool.append(
            Highlight(
                kind="decision",
                label=HIGHLIGHT_LABEL["decision"],
                summary=summary[:160],
                start_ms=start_ms,
                end_ms=end_ms,
                evidence=valid,
            )
        )

    # 2) 업무 후보가 도출된 구간
    for cand in candidates:
        summary = (cand.title or "").strip()
        if not summary:
            continue
        resolved = _resolve_span(cand.evidence, spans)
        if resolved is None:
            continue
        valid, start_ms, end_ms = resolved
        pool.append(
            Highlight(
                kind="task",
                label=HIGHLIGHT_LABEL["task"],
                summary=summary[:160],
                start_ms=start_ms,
                end_ms=end_ms,
                evidence=valid,
            )
        )

    # 3) 제안 → 동의·보완·결정으로 이어진 합의 구간
    for idx, first in enumerate(ordered):
        if first.label != "proposal":
            continue
        proposal_text = (first.text or "").strip()
        if not proposal_text:
            continue
        window_end = min(len(ordered), idx + 1 + CONSENSUS_MAX_STEP)
        for follow in ordered[idx + 1 : window_end]:
            if follow.start_ms - first.end_ms > CONSENSUS_GAP_MS:
                break
            if follow.label in ("agreement", "refinement", "decision"):
                resolved = _resolve_span([first.id, follow.id], spans)
                if resolved is not None:
                    valid, start_ms, end_ms = resolved
                    pool.append(
                        Highlight(
                            kind="consensus",
                            label=HIGHLIGHT_LABEL["consensus"],
                            summary=proposal_text[:160],
                            start_ms=start_ms,
                            end_ms=end_ms,
                            evidence=valid,
                        )
                    )
                break

    # 우선순위(결정 > 업무 도출 > 제안·합의)로 근거가 절반 이상 겹치는 항목을 정리
    pool.sort(key=lambda h: (_KIND_PRIORITY.get(h.kind, 9), h.start_ms, h.end_ms))
    chosen: list[Highlight] = []
    chosen_sets: list[set[int]] = []
    for item in pool:
        ev_set = set(item.evidence)
        if any(_overlap_ratio(ev_set, prev) > 0.5 for prev in chosen_sets):
            continue
        chosen.append(item)
        chosen_sets.append(ev_set)
        if len(chosen) >= limit:
            break

    # 최종 반환은 반드시 시간 순 (순위표·중요도 순 정렬 금지)
    chosen.sort(key=lambda h: (h.start_ms, h.end_ms, _KIND_PRIORITY.get(h.kind, 9)))
    return chosen
