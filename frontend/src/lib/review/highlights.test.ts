import { deepStrictEqual, strictEqual } from 'node:assert/strict';
import { describe, it } from 'node:test';

import { highlightViews, type MeetingHighlight } from './highlights.ts';

describe('highlightViews (AI-REVIEW-009)', () => {
  it('시간 순서를 유지하고 시각 범위를 표시한다', () => {
    const raw: MeetingHighlight[] = [
      {
        kind: 'decision',
        label: '결정',
        summary: '인증 방식은 세션 쿠키로 확정',
        start_ms: 65_000,
        end_ms: 95_000,
        evidence_utterance_ids: [3, 4],
      },
      {
        kind: 'task',
        label: '업무 도출',
        summary: '로그인 API 구현',
        start_ms: 120_000,
        end_ms: 120_000,
        evidence_utterance_ids: [8],
      },
    ];
    const views = highlightViews(raw);
    strictEqual(views.length, 2);
    strictEqual(views[0]?.at, '1:05 ~ 1:35');
    strictEqual(views[1]?.at, '2:00');
    deepStrictEqual(views[0]?.evidence, [3, 4]);
  });

  it('요약이나 근거가 비어 있는 항목은 화면에 올리지 않는다', () => {
    const views = highlightViews([
      {
        kind: 'decision',
        label: '결정',
        summary: '   ',
        start_ms: 10_000,
        end_ms: 20_000,
        evidence_utterance_ids: [1],
      },
      {
        kind: 'task',
        label: '업무 도출',
        summary: '근거 없음',
        start_ms: 10_000,
        end_ms: 20_000,
        evidence_utterance_ids: [],
      },
    ]);
    strictEqual(views.length, 0);
  });
});
