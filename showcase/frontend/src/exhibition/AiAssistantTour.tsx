import { useEffect, useRef, useState } from 'react';
import { isAbortError, showcaseApi } from '../api.ts';
import { InferenceLoadingCard } from '../components/InferenceLoadingCard.tsx';
import { fmtLatency, fmtLatencyTransparent } from '../labels.ts';

interface AiAssistantTourProps {
  corpus: Array<Record<string, unknown>>;
  sampleQuestions: string[];
  smartAssistPreset: Record<string, any> | undefined;
  onRunComplete?: () => void;
  onNextCourse: () => void;
}

const HALLUCINATION_QUESTION = '오늘 전시장 점심 메뉴는 무엇인가요?';

export function AiAssistantTour({
  corpus,
  sampleQuestions,
  smartAssistPreset,
  onRunComplete,
  onNextCourse,
}: AiAssistantTourProps) {
  const q1 = sampleQuestions[0] ?? '왜 외부 유료 서버 대신 이 컴퓨터에서 AI를 돌리기로 했나요?';
  const q2 = sampleQuestions[1] ?? '기여도 화면에 순위표를 안 넣는 원칙은 무엇인가요?';

  const quickCards = [
    {
      badge: '근거 확인 질문 1',
      badgeTone: 'badge--accent',
      question: q1,
      hint: '1주차 회의록에서 실제 이유를 찾아 인용합니다',
    },
    {
      badge: '근거 확인 질문 2',
      badgeTone: 'badge--accent',
      question: q2,
      hint: '팀 합의 원칙을 원문 발언 번호와 함께 답합니다',
    },
    {
      badge: '거짓말 테스트 (강추!)',
      badgeTone: 'badge--warn',
      question: HALLUCINATION_QUESTION,
      hint: '회의록에 없는 질문을 했을 때 지어내지 않는지 시험해 보세요',
      isTest: true,
    },
  ];

  const [question, setQuestion] = useState(q1);
  const [qaBusy, setQaBusy] = useState(false);
  const [qaError, setQaError] = useState<string | null>(null);
  const [qaRes, setQaRes] = useState<Awaited<ReturnType<typeof showcaseApi.semanticQa>> | null>(null);
  const qaAbortRef = useRef<AbortController | null>(null);
  const qaBusyRef = useRef(false);

  const [chatText, setChatText] = useState<string>(
    smartAssistPreset?.chat_message ??
      '@김민수 이번 주 금요일까지 전시 발표 자료 최종 점검 부탁드려요',
  );
  const [draftBusy, setDraftBusy] = useState(false);
  const [draftError, setDraftError] = useState<string | null>(null);
  const [draftRes, setDraftRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.chatToTaskDraft>> | null
  >(null);
  const draftAbortRef = useRef<AbortController | null>(null);
  const draftBusyRef = useRef(false);

  const [briefBusy, setBriefBusy] = useState(false);
  const [briefError, setBriefError] = useState<string | null>(null);
  const [briefRes, setBriefRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.preMeetingBrief>> | null
  >(null);
  const briefAbortRef = useRef<AbortController | null>(null);
  const briefBusyRef = useRef(false);

  const onRunCompleteRef = useRef(onRunComplete);
  onRunCompleteRef.current = onRunComplete;

  useEffect(() => {
    if (smartAssistPreset?.chat_message) {
      setChatText(smartAssistPreset.chat_message);
    }
  }, [smartAssistPreset?.chat_message]);

  useEffect(() => {
    if (sampleQuestions[0]) {
      setQuestion(sampleQuestions[0]);
    }
  }, [sampleQuestions]);

  useEffect(
    () => () => {
      qaAbortRef.current?.abort();
      draftAbortRef.current?.abort();
      briefAbortRef.current?.abort();
    },
    [],
  );

  const ask = async (customQuery?: string) => {
    const query = (customQuery ?? question).trim();
    if (!query || qaBusyRef.current) return;
    qaBusyRef.current = true;
    qaAbortRef.current?.abort();
    const ctrl = new AbortController();
    qaAbortRef.current = ctrl;
    setQuestion(query);
    setQaBusy(true);
    setQaError(null);
    try {
      const res = await showcaseApi.semanticQa(
        { question: query, corpus, top_k: 4, use_llm: true },
        ctrl.signal,
      );
      setQaRes(res);
      onRunCompleteRef.current?.();
    } catch (e) {
      if (!isAbortError(e)) {
        setQaError(e instanceof Error ? e.message : '질문 처리에 실패했습니다.');
      }
    } finally {
      if (qaAbortRef.current === ctrl) qaAbortRef.current = null;
      qaBusyRef.current = false;
      setQaBusy(false);
    }
  };

  const runDraft = async () => {
    if (draftBusyRef.current || !chatText.trim()) return;
    draftBusyRef.current = true;
    draftAbortRef.current?.abort();
    const ctrl = new AbortController();
    draftAbortRef.current = ctrl;
    setDraftBusy(true);
    setDraftError(null);
    try {
      const res = await showcaseApi.chatToTaskDraft(
        {
          message_text: chatText,
          existing_tasks: smartAssistPreset?.existing_tasks ?? [
            { id: 12, title: '전시 발표 자료 최종 점검 및 리허설', status: 'in_progress' },
            { id: 18, title: '부스 안내 포스터 인쇄 발주', status: 'todo' },
          ],
          member_names: smartAssistPreset?.member_names ?? ['김민수', '이하늘', '박서연'],
        },
        ctrl.signal,
      );
      setDraftRes(res);
      onRunCompleteRef.current?.();
    } catch (e) {
      if (!isAbortError(e)) {
        setDraftError(e instanceof Error ? e.message : '할 일 초안 분석에 실패했습니다.');
      }
    } finally {
      if (draftAbortRef.current === ctrl) draftAbortRef.current = null;
      draftBusyRef.current = false;
      setDraftBusy(false);
    }
  };

  const runBrief = async () => {
    if (briefBusyRef.current) return;
    briefBusyRef.current = true;
    briefAbortRef.current?.abort();
    const ctrl = new AbortController();
    briefAbortRef.current = ctrl;
    setBriefBusy(true);
    setBriefError(null);
    try {
      const res = await showcaseApi.preMeetingBrief(
        smartAssistPreset?.brief_input ?? { project_name: '전시회 준비팀' },
        ctrl.signal,
      );
      setBriefRes(res);
      onRunCompleteRef.current?.();
    } catch (e) {
      if (!isAbortError(e)) {
        setBriefError(e instanceof Error ? e.message : '브리핑 생성에 실패했습니다.');
      }
    } finally {
      if (briefAbortRef.current === ctrl) briefAbortRef.current = null;
      briefBusyRef.current = false;
      setBriefBusy(false);
    }
  };

  const qaLatencyBadge = qaRes
    ? !qaRes.grounded && qaRes.llm_engine === 'none'
      ? `실시간 검색 (${fmtLatency(qaRes.latency_ms)}) · 근거 없어 AI 답변 생략`
      : fmtLatency(qaRes.latency_ms)
    : '';

  return (
    <div className="ex-tour">
      <div className="ex-tour__head">
        <div>
          <span className="badge badge--accent">코스 03 · 거짓말 방지 · 팀 비서</span>
          <h1 className="ex-tour__title">지난 회의 AI에게 물어보기 (거짓말 테스트)</h1>
          <p className="ex-tour__sub">
            일반 AI는 모르는 내용도 그럴듯하게 지어내곤 합니다. TeamFlow AI는{' '}
            <strong>실제 회의록에 근거가 있을 때만 답하고, 없는 내용은 솔직히 모른다고 답하는지</strong>{' '}
            직접 시험해 보세요.
          </p>
        </div>
      </div>

      {/* Section A: 근거 기반 Q&A + 거짓말 방지 테스트 */}
      <div className="card" style={{ gap: 16 }}>
        <div>
          <span className="field-inline__label">
            1단계 · 아래 질문 카드 중 하나를 눌러 보세요 (특히 노란색 거짓말 테스트를 추천합니다!)
          </span>
          <div className="ex-qa-cards">
            {quickCards.map((item) => (
              <button
                key={item.question}
                type="button"
                className={`ex-qa-card${item.isTest ? ' ex-qa-card--test' : ''}`}
                disabled={qaBusy}
                onClick={() => void ask(item.question)}
              >
                <span className={`badge ${item.badgeTone}`}>{item.badge}</span>
                <strong>“{item.question}”</strong>
                <span className="muted" style={{ fontSize: 12 }}>
                  {item.hint}
                </span>
              </button>
            ))}
          </div>
        </div>

        <form
          className="row"
          onSubmit={(e) => {
            e.preventDefault();
            void ask();
          }}
        >
          <label className="sr-only" htmlFor="ex-qa-input">
            지난 회의록에 직접 질문하기
          </label>
          <input
            id="ex-qa-input"
            type="text"
            className="input"
            style={{ flex: 1, minWidth: 220, minHeight: 46 }}
            value={question}
            disabled={qaBusy}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="원하는 질문을 직접 써 보셔도 됩니다 (예: 우리 학교 학식 메뉴는?)"
          />
          <button
            type="submit"
            className="btn btn--primary"
            style={{ minHeight: 46, padding: '0 22px' }}
            disabled={qaBusy || !question.trim()}
          >
            {qaBusy ? '회의록 찾는 중…' : 'AI에게 물어보기'}
          </button>
        </form>

        {corpus.length > 0 && (
          <details className="ex-details">
            <summary>AI가 참고하는 지난 회의록 원문 미리보기 ({corpus.length}건)</summary>
            <div className="ex-details__body">
              <div className="seg-list ex-scroll-list" style={{ maxHeight: 340 }}>
                {corpus.map((item, idx) => (
                  <div key={idx} className="seg-row">
                    <div className="seg-row__head">
                      <span>
                        <strong>{String(item.speaker ?? '발언자')}</strong> ·{' '}
                        {String(item.meeting_title ?? '지난 회의')}
                      </span>
                      <span className="mono muted">#{String(item.utterance_id ?? idx + 1)}</span>
                    </div>
                    <p className="seg-row__text">{String(item.text ?? '')}</p>
                  </div>
                ))}
              </div>
              {corpus.length > 3 && (
                <span className="ex-scroll-hint">
                  목록을 아래로 스크롤하면 {corpus.length}건 원문을 모두 볼 수 있습니다.
                </span>
              )}
            </div>
          </details>
        )}

        <div role="alert" aria-live="assertive" className="alert-slot">
          {qaError && <div className="err-box">{qaError}</div>}
        </div>

        {qaBusy && (
          <InferenceLoadingCard
            label="지난 회의록에서 근거 발언을 찾고 있습니다…"
            onCancel={() => qaAbortRef.current?.abort()}
          />
        )}

        {qaRes && !qaBusy && (
          <div className={`ex-qa-result ${qaRes.grounded ? 'is-grounded' : 'is-refused'}`}>
            <div className="row" style={{ justifyContent: 'space-between' }}>
              <div className="row">
                <span className={`badge ${qaRes.grounded ? 'badge--ok' : 'badge--warn'}`}>
                  {qaRes.grounded
                    ? '근거 확인됨 · 원문 기반 답변'
                    : '거짓말 방지 작동 · 회의록에 없는 내용'}
                </span>
                <span
                  className="badge mono"
                  title={
                    !qaRes.grounded && qaRes.llm_engine === 'none'
                      ? '1단계 의미 검색에서 관련 근거가 없어 생성 AI를 호출하지 않고 즉시 거절했습니다.'
                      : '실제 이 PC 그래픽카드에서 계산된 처리 시간입니다.'
                  }
                >
                  {qaLatencyBadge}
                </span>
              </div>
              {!qaRes.grounded && (
                <span className="muted" style={{ fontSize: 12 }}>
                  관련 근거가 부족해 추측하지 않았습니다
                </span>
              )}
            </div>

            <p className="ex-qa-result__answer">{qaRes.answer}</p>

            {qaRes.citations.length > 0 && (
              <div className="sub-section">
                <span className="field-inline__label">
                  AI가 근거로 삼은 실제 회의 발언 ({qaRes.citations.length}건)
                </span>
                <div className="seg-list" style={{ maxHeight: 240 }}>
                  {qaRes.citations.map((c) => (
                    <div key={c.utterance_id} className="seg-row">
                      <div className="seg-row__head">
                        <span>
                          <strong>{c.speaker}</strong> · {c.meeting_title}
                        </span>
                        <span className="badge badge--accent mono">
                          원문 #{c.utterance_id} · 관련도 {Math.round(c.similarity * 100)}%
                        </span>
                      </div>
                      <p className="seg-row__text">“{c.text}”</p>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Section B: 팀 업무 비서 2종 (채팅→할 일 중복 경고 + 30초 브리핑) */}
      <div className="grid-2">
        <div className="card">
          <div>
            <span className="badge badge--accent">팀 채팅 비서</span>
            <h2 style={{ margin: '6px 0 0', fontSize: 17 }}>채팅 → 할 일 변환 & 중복 경고</h2>
          </div>
          <p className="muted" style={{ margin: 0, fontSize: 13 }}>
            팀 채팅 한 줄을 할 일 카드로 바꾸면서, 이미 비슷한 일이 등록되어 있으면 미리 경고해 줍니다.
          </p>
          <label className="sr-only" htmlFor="ex-chat-draft-input">
            팀 채팅 문장
          </label>
          <textarea
            id="ex-chat-draft-input"
            className="textarea"
            style={{ minHeight: 74 }}
            value={chatText}
            disabled={draftBusy}
            onChange={(e) => setChatText(e.target.value)}
          />
          <button
            type="button"
            className="btn btn--primary"
            style={{ minHeight: 46 }}
            disabled={draftBusy || !chatText.trim()}
            onClick={() => void runDraft()}
          >
            {draftBusy ? '중복 여부 확인 중…' : '이 채팅으로 할 일 & 중복 확인하기'}
          </button>

          <div role="alert" aria-live="assertive" className="alert-slot">
            {draftError && <div className="err-box">{draftError}</div>}
          </div>

          {draftBusy && (
            <InferenceLoadingCard
              label="채팅에서 담당자·마감일·중복 업무를 확인하는 중…"
              onCancel={() => draftAbortRef.current?.abort()}
            />
          )}

          {draftRes && !draftBusy && (
            <div className="ex-task-card">
              {draftRes.is_likely_task === false ? (
                <div className="row" style={{ justifyContent: 'space-between' }}>
                  <span className="badge badge--warn">일상 대화 · 할 일 등록 비추천</span>
                  <span className="badge mono">
                    {fmtLatencyTransparent(draftRes.latency_ms, { kind: 'search' })}
                  </span>
                </div>
              ) : (
                <>
                  <div className="ex-task-card__title">제안 제목: {draftRes.suggested_title}</div>
                  <div className="row">
                    {draftRes.suggested_assignee_hint && (
                      <span className="badge">담당 제안: {draftRes.suggested_assignee_hint}</span>
                    )}
                    {draftRes.suggested_due_date && (
                      <span className="badge badge--accent">
                        마감 제안: {draftRes.suggested_due_date}
                      </span>
                    )}
                    <span className="badge mono">
                      {fmtLatencyTransparent(draftRes.latency_ms, { kind: 'search' })}
                    </span>
                  </div>
                </>
              )}
              {draftRes.non_task_note && (
                <div className="ex-dup-alert">
                  <strong>일상 대화 안내:</strong> {draftRes.non_task_note}
                </div>
              )}
              {draftRes.has_duplicate_warning ? (
                <div className="ex-dup-alert">
                  <strong>중복 업무 감지!</strong> 이미 비슷한 일이 진행 중입니다:{' '}
                  {draftRes.similar_existing_tasks
                    .filter((t) => t.similarity >= 0.65)
                    .map((t) => `“${t.title}” (유사도 ${Math.round(t.similarity * 100)}%)`)
                    .join(', ')}
                </div>
              ) : (
                !draftRes.non_task_note && (
                  <span className="muted" style={{ fontSize: 12 }}>
                    기존 할 일 보드와 겹치는 항목이 없습니다.
                  </span>
                )
              )}
            </div>
          )}
        </div>

        <div className="card">
          <div>
            <span className="badge badge--accent">회의 시작 전 비서</span>
            <h2 style={{ margin: '6px 0 0', fontSize: 17 }}>회의 전 30초 브리핑 만들기</h2>
          </div>
          <p className="muted" style={{ margin: 0, fontSize: 13 }}>
            회의에 들어가기 직전, 지난 회의에서 밀린 일·미해결 쟁점·오늘 논의할 안건을 3줄로 요약합니다.
          </p>
          <button
            type="button"
            className="btn btn--primary"
            style={{ minHeight: 46 }}
            disabled={briefBusy}
            onClick={() => void runBrief()}
          >
            {briefBusy ? '30초 브리핑 정리 중…' : '오늘 회의 30초 브리핑 만들기'}
          </button>

          <div role="alert" aria-live="assertive" className="alert-slot">
            {briefError && <div className="err-box">{briefError}</div>}
          </div>

          {briefBusy && (
            <InferenceLoadingCard
              label="밀린 할 일과 지난 회의 안건을 요약하는 중…"
              onCancel={() => briefAbortRef.current?.abort()}
            />
          )}

          {briefRes && !briefBusy && (
            <div style={{ display: 'grid', gap: 10 }}>
              <div className="row">
                <span className="badge badge--ok">{briefRes.headline}</span>
                <span
                  className="badge mono"
                  title="사실 데이터 기반 규칙 합성 엔진이 밀린 업무와 안건을 지연 없이 정리했습니다."
                >
                  {fmtLatencyTransparent(briefRes.latency_ms, { kind: 'rule' })}
                </span>
              </div>
              <div className="seg-list">
                {briefRes.bullets.map((b, i) => (
                  <div key={i} className="seg-row">
                    <strong>{b.label}</strong>
                    <span className="muted" style={{ fontSize: 13 }}>
                      {b.detail}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>

      <div className="ex-next-bar">
        <span>마지막으로 이 모든 AI가 정말 지금 눈앞의 PC 그래픽카드 안에서 도는지 확인해 보세요.</span>
        <button type="button" className="btn btn--primary" onClick={onNextCourse}>
          마지막 체험: 이 PC 그래픽카드 내부 보기 →
        </button>
      </div>
    </div>
  );
}
