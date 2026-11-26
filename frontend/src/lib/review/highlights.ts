/**
 * 회의 핵심 구간 표시 (요구사항 정의서 §12 `AI-REVIEW-009`).
 *
 * 서버가 시간 순으로 선별한 핵심 구간을 화면용 뷰로 옮깁니다.
 * 화자 이름이나 점수 순 정렬은 하지 않습니다.
 */

import { evidenceMomentText } from './moment.ts';

export interface MeetingHighlight {
  kind: string;
  label: string;
  summary: string;
  start_ms: number;
  end_ms: number;
  evidence_utterance_ids: number[];
}

export interface HighlightView {
  kind: string;
  label: string;
  summary: string;
  at: string | null;
  evidence: number[];
}

function spanText(startMs: number, endMs: number): string | null {
  const from = evidenceMomentText(startMs);
  const to = evidenceMomentText(endMs);
  if (from === null) return null;
  return to === null || to === from ? from : `${from} ~ ${to}`;
}

export function highlightViews(items: readonly MeetingHighlight[]): HighlightView[] {
  return items
    .map((item) => ({
      kind: item.kind,
      label: item.label.trim() || item.kind,
      summary: item.summary.trim(),
      at: spanText(item.start_ms, item.end_ms),
      evidence: [...(item.evidence_utterance_ids ?? [])],
    }))
    .filter((view) => view.summary !== '' && view.evidence.length > 0);
}
