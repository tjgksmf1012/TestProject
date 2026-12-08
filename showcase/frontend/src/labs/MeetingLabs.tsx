import { useEffect, useMemo, useRef, useState } from 'react';
import { isAbortError, showcaseApi } from '../api.ts';
import { InferenceLoadingCard } from '../components/InferenceLoadingCard.tsx';
import {
  fmtLatency,
  labelEngine,
  labelSeverity,
  UTTERANCE_TYPE_LABEL,
} from '../labels.ts';

export interface ScriptUtterance {
  id: number;
  speaker: string;
  text: string;
  start_sec: number;
  end_sec: number;
}

function toScriptText(list: ScriptUtterance[]): string {
  return list.map((u) => `${u.speaker}: ${u.text}`).join('\n');
}

/**
 * SCFE-005: 문장 내 시각(`14:30`)이나 URL(`https://`) 콜론을 화자 구분자로 오인하지 않도록
 * 행 앞부분의 화자 패턴(`/^([^:\n]{1,32}):\s*(.+)$/`)으로 파싱하고,
 * 기준 프리셋·전사 데이터와 일치하는 줄의 원본 타임스탬프(`start_sec`/`end_sec`)를 보존합니다.
 */
function parseScriptText(
  raw: string,
  reference: readonly ScriptUtterance[],
): ScriptUtterance[] {
  const refByKey = new Map<string, ScriptUtterance>();
  for (const r of reference) {
    refByKey.set(`${r.speaker.trim()}::${r.text.trim()}`, r);
  }
  return raw
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line, idx) => {
      const m = /^([^:\n/]{1,32}):\s+(.+)$/.exec(line);
      const speaker = m ? m[1]!.trim() : `발언자 ${(idx % 2) + 1}`;
      const text = m ? m[2]!.trim() : line;
      const matched = refByKey.get(`${speaker}::${text}`);
      return {
        id: idx + 1,
        speaker,
        text,
        start_sec: matched ? matched.start_sec : idx * 5,
        end_sec: matched ? matched.end_sec : idx * 5 + 4.5,
      };
    });
}

export function MeetingLabs({
  mode,
  initialUtterances,
  presetSprintUtterances,
  inefficientPreset,
  transferredNonce,
  onRunComplete,
}: {
  mode: 'meeting' | 'utterance' | 'inefficiency';
  initialUtterances: ScriptUtterance[];
  presetSprintUtterances: ScriptUtterance[];
  inefficientPreset: ScriptUtterance[];
  transferredNonce: number;
  onRunComplete: () => void;
}) {
  const defaultSource = mode === 'inefficiency' ? inefficientPreset : initialUtterances;
  const [script, setScript] = useState(() => toScriptText(defaultSource));
  const [sourceRef, setSourceRef] = useState<ScriptUtterance[]>(defaultSource);
  const scriptDirtyRef = useRef(false);
  const lastTransferRef = useRef(transferredNonce);

  const [aiMode, setAiMode] = useState<'hybrid' | 'rule'>('hybrid');
  const [useSemantic, setUseSemantic] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [highlightedId, setHighlightedId] = useState<number | null>(null);
  const [meetingRes, setMeetingRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.analyzeMeeting>> | null
  >(null);
  const [uttRes, setUttRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.classifyUtterances>> | null
  >(null);
  const [ineffRes, setIneffRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.analyzeInefficiency>> | null
  >(null);
  const abortRef = useRef<AbortController | null>(null);
  const uttRefs = useRef(new Map<number, HTMLDivElement>());

  useEffect(() => () => abortRef.current?.abort(), []);

  // SCFE-005: 비동기 프리셋이 로드되거나 STT 에서 전사 결과가 전달되면 스크립트 자동 동기화
  useEffect(() => {
    if (transferredNonce !== lastTransferRef.current && mode === 'meeting') {
      lastTransferRef.current = transferredNonce;
      scriptDirtyRef.current = false;
      setScript(toScriptText(initialUtterances));
      setSourceRef(initialUtterances);
      setMeetingRes(null);
      return;
    }
    const target = mode === 'inefficiency' ? inefficientPreset : initialUtterances;
    if (!scriptDirtyRef.current && target.length > 0 && script.trim() === '') {
      setScript(toScriptText(target));
      setSourceRef(target);
    }
  }, [mode, initialUtterances, inefficientPreset, transferredNonce, script]);

  const parsedUtterances = useMemo(
    () => parseScriptText(script, sourceRef),
    [script, sourceRef],
  );

  const jumpToEvidence = (id: number) => {
    setHighlightedId(id);
    requestAnimationFrame(() => {
      uttRefs.current.get(id)?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    });
  };

  const run = async () => {
    if (busy || !script.trim()) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setBusy(true);
    setError(null);
    setHighlightedId(null);
    try {
      const utterances = parsedUtterances;
      if (utterances.length === 0) {
        throw new Error('분석할 발언 내용을 한 줄 이상 입력해 주세요.');
      }
      if (mode === 'meeting') {
        setMeetingRes(
          await showcaseApi.analyzeMeeting({ utterances, mode: aiMode }, ctrl.signal),
        );
      } else if (mode === 'utterance') {
        setUttRes(
          await showcaseApi.classifyUtterances({ utterances, mode: aiMode }, ctrl.signal),
        );
      } else {
        setIneffRes(
          await showcaseApi.analyzeInefficiency(
            { utterances, use_semantic: useSemantic },
            ctrl.signal,
          ),
        );
      }
      onRunComplete();
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : '분석에 실패했습니다.');
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
      setBusy(false);
    }
  };

  const title =
    mode === 'meeting'
      ? '회의 종합 분석 · 업무 추출 · 핵심 구간'
      : mode === 'utterance'
        ? '한국어 13종 발언 유형 분류'
        : '회의 비효율 5대 패턴 관찰';

  const sub =
    mode === 'meeting'
      ? '요약 · 결정사항 · 근거 발언이 연결된 업무 후보와 미해결 항목을 한 번에 정리합니다'
      : mode === 'utterance'
        ? '질문·제안·결정·동의·반대 의견 등 13종 한국어 발언 의도를 자동 분류합니다'
        : '반복 논의 · 주제 이탈 · 동시 발언 · 발언 편중 · 미응답 질문을 자동으로 짚어냅니다';

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">{title}</h1>
          <p className="stage__sub">{sub}</p>
        </div>
        <div className="row">
          <button
            type="button"
            className="btn btn--sm"
            disabled={busy || presetSprintUtterances.length === 0}
            onClick={() => {
              scriptDirtyRef.current = false;
              setSourceRef(presetSprintUtterances);
              setScript(toScriptText(presetSprintUtterances));
            }}
          >
            스프린트 회의 샘플
          </button>
          <button
            type="button"
            className="btn btn--sm"
            disabled={busy || inefficientPreset.length === 0}
            onClick={() => {
              scriptDirtyRef.current = false;
              setSourceRef(inefficientPreset);
              setScript(toScriptText(inefficientPreset));
            }}
          >
            비효율 패턴 샘플
          </button>
        </div>
      </div>

      <div className="card">
        <label className="field-stack" htmlFor={`ml-script-${mode}`}>
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <span className="field-inline__label">회의 발언 원문 (`이름: 발언` 형식)</span>
            <span className="mono muted" style={{ fontSize: 11 }}>
              {parsedUtterances.length}줄
            </span>
          </div>
          <textarea
            id={`ml-script-${mode}`}
            className="textarea"
            value={script}
            onChange={(e) => {
              scriptDirtyRef.current = true;
              setScript(e.target.value);
            }}
          />
        </label>
        <div className="row">
          {mode !== 'inefficiency' ? (
            <label className="field-inline" htmlFor={`ml-mode-${mode}`}>
              <span className="field-inline__label">분석 방식</span>
              <select
                id={`ml-mode-${mode}`}
                className="select"
                value={aiMode}
                onChange={(e) => setAiMode(e.target.value as 'hybrid' | 'rule')}
              >
                <option value="hybrid">로컬 LLM + 구조화 (권장)</option>
                <option value="rule">규칙 분석만 (초고속)</option>
              </select>
            </label>
          ) : (
            <label className="row" style={{ gap: 6, fontSize: 13 }}>
              <input
                type="checkbox"
                checked={useSemantic}
                onChange={(e) => setUseSemantic(e.target.checked)}
              />
              의미 유사도 분석 포함 (bge-m3)
            </label>
          )}
          <button
            type="button"
            className="btn btn--primary"
            disabled={busy || !script.trim()}
            onClick={() => void run()}
          >
            {busy ? '분석 중…' : '분석 실행'}
          </button>
        </div>
        <div role="alert" aria-live="assertive" className="alert-slot">
          {error && <div className="err-box">{error}</div>}
        </div>
      </div>

      {busy && (
        <InferenceLoadingCard
          label="회의 AI 분석 실행 중…"
          onCancel={() => abortRef.current?.abort()}
        />
      )}

      {mode === 'meeting' && meetingRes && !busy && (
        <>
          <div className="grid-2">
            <div className="card">
              <div className="row" style={{ justifyContent: 'space-between' }}>
                <strong>요약 & 결정사항</strong>
                <div className="row">
                  <span className="badge badge--accent">{labelEngine(meetingRes.engine)}</span>
                  <span className="badge badge--ok mono">{fmtLatency(meetingRes.latency_ms)}</span>
                </div>
              </div>
              <p style={{ margin: 0, fontSize: 14, lineHeight: 1.6 }}>{meetingRes.summary}</p>
              {meetingRes.decisions.length > 0 && (
                <div className="seg-list">
                  {meetingRes.decisions.map((d, i) => (
                    <div key={i} className="seg-row">
                      <span className="badge badge--accent">결정</span>
                      <p className="seg-row__text">{d}</p>
                    </div>
                  ))}
                </div>
              )}
              {meetingRes.unresolved_issues.length > 0 && (
                <div className="sub-section">
                  <strong style={{ fontSize: 13 }}>미해결 항목 ({meetingRes.unresolved_issues.length}건)</strong>
                  <ul className="plain-list">
                    {meetingRes.unresolved_issues.map((item, i) => (
                      <li key={i}>{item}</li>
                    ))}
                  </ul>
                </div>
              )}
              {meetingRes.next_agenda.length > 0 && (
                <div className="sub-section">
                  <strong style={{ fontSize: 13 }}>다음 회의 안건 ({meetingRes.next_agenda.length}건)</strong>
                  <ul className="plain-list">
                    {meetingRes.next_agenda.map((item, i) => (
                      <li key={i}>{item}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>

            <div className="card">
              <strong>추출된 업무 후보 ({meetingRes.tasks.length}건)</strong>
              <div className="seg-list">
                {meetingRes.tasks.length === 0 ? (
                  <span className="muted" style={{ fontSize: 13 }}>
                    추출된 업무 후보가 없습니다.
                  </span>
                ) : (
                  meetingRes.tasks.map((t, i) => (
                    <div key={i} className="seg-row">
                      <div className="seg-row__head">
                        <strong>{t.title}</strong>
                        <div className="row">
                          {t.evidence_ids.length > 0 ? (
                            t.evidence_ids.map((eid) => (
                              <button
                                key={eid}
                                type="button"
                                className="badge badge--clickable mono"
                                onClick={() => jumpToEvidence(eid)}
                                title={`발언 #${eid} 원문 보기`}
                              >
                                근거 #{eid}
                              </button>
                            ))
                          ) : (
                            <span className="badge">근거 없음</span>
                          )}
                        </div>
                      </div>
                      <div className="row" style={{ fontSize: 12 }}>
                        {t.assignee_hint && !/^(null|none|n\/a|미정|없음)$/i.test(t.assignee_hint.trim()) && (
                          <span className="badge">담당: {t.assignee_hint}</span>
                        )}
                        {t.due_date_hint && !/^(null|none|n\/a|미정|없음)$/i.test(t.due_date_hint.trim()) && (
                          <span className="badge badge--warn">기한: {t.due_date_hint}</span>
                        )}
                      </div>
                    </div>
                  ))
                )}
              </div>

              {meetingRes.highlights.length > 0 && (
                <div className="sub-section">
                  <strong style={{ fontSize: 13 }}>핵심 구간 ({meetingRes.highlights.length}건)</strong>
                  <div className="seg-list">
                    {meetingRes.highlights.map((hl, i) => (
                      <div key={i} className="seg-row">
                        <div className="seg-row__head">
                          <div className="row">
                            <span className="badge badge--accent">{hl.reason}</span>
                            <strong>{hl.speaker}</strong>
                          </div>
                          <button
                            type="button"
                            className="badge badge--clickable mono"
                            onClick={() => jumpToEvidence(hl.utterance_id)}
                          >
                            #{hl.utterance_id}
                          </button>
                        </div>
                        <p className="seg-row__text">{hl.text}</p>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>

          <div className="card">
            <strong>발언 번호 참조표 (근거 #ID 클릭 시 해당 발언 강조)</strong>
            <div className="seg-list">
              {parsedUtterances.map((u) => (
                <div
                  key={u.id}
                  ref={(el) => {
                    if (el) uttRefs.current.set(u.id, el);
                    else uttRefs.current.delete(u.id);
                  }}
                  className={`seg-row${highlightedId === u.id ? ' seg-row--highlight' : ''}`}
                >
                  <div className="seg-row__head">
                    <strong>{u.speaker}</strong>
                    <span className="mono muted">#{u.id}</span>
                  </div>
                  <p className="seg-row__text">{u.text}</p>
                </div>
              ))}
            </div>
          </div>
        </>
      )}

      {mode === 'utterance' && uttRes && !busy && (
        <div className="card">
          <div className="row">
            <span className="badge badge--accent">{labelEngine(uttRes.engine)}</span>
            <span className="badge badge--ok mono">{fmtLatency(uttRes.latency_ms)}</span>
            <span className="badge">총 {uttRes.items.length}건</span>
          </div>
          {Object.keys(uttRes.distribution ?? {}).length > 0 && (
            <div className="row" aria-label="발언 유형별 분포">
              {Object.entries(uttRes.distribution)
                .filter(([, count]) => count > 0)
                .map(([key, count]) => (
                  <span key={key} className="badge">
                    {UTTERANCE_TYPE_LABEL[key] ?? key} <strong>{count}</strong>
                  </span>
                ))}
            </div>
          )}
          <div className="seg-list">
            {uttRes.items.map((item) => (
              <div key={item.index} className="seg-row">
                <div className="seg-row__head">
                  <div className="row">
                    <strong>{item.speaker}</strong>
                    <span className="badge badge--accent">{item.label_ko}</span>
                  </div>
                  <span className="mono muted">{Math.round(item.confidence * 100)}%</span>
                </div>
                <p className="seg-row__text">{item.text}</p>
              </div>
            ))}
          </div>
        </div>
      )}

      {mode === 'inefficiency' && ineffRes && !busy && (
        <>
          <div className="card">
            <div className="row">
              <span className="badge badge--accent">{labelEngine(ineffRes.engine)}</span>
              <span className="badge badge--ok mono">{fmtLatency(ineffRes.latency_ms)}</span>
              <span className="badge badge--warn">관찰 {ineffRes.signal_count}건</span>
            </div>
            <p className="muted" style={{ margin: 0, fontSize: 12 }}>
              자동으로 짚어낸 구간입니다. 실제 문제 여부는 팀이 판단하세요.
            </p>
            <div className="seg-list">
              {ineffRes.signals.length === 0 ? (
                <span className="muted">탐지된 비효율 패턴이 없습니다.</span>
              ) : (
                ineffRes.signals.map((sig, i) => (
                  <div key={i} className="seg-row">
                    <div className="seg-row__head">
                      <div className="row">
                        <span className="badge badge--warn">{sig.kind_ko}</span>
                        <span
                          className={`badge ${
                            sig.severity === 'high' ? 'badge--danger' : ''
                          }`}
                        >
                          강도: {labelSeverity(sig.severity)}
                        </span>
                        <span className="badge badge--accent">{labelEngine(sig.method)}</span>
                        {Number.isFinite(sig.score) && sig.score > 0 && (
                          <span className="mono muted">
                            {sig.method === 'semantic'
                              ? `유사도 ${Math.round(sig.score * 100)}%`
                              : `지표 ${sig.score.toFixed(2)}`}
                          </span>
                        )}
                      </div>
                      {(sig.utterance_ids ?? []).length > 0 && (
                        <div className="row">
                          {(sig.utterance_ids ?? []).map((uid) => (
                            <button
                              key={uid}
                              type="button"
                              className="badge badge--clickable mono"
                              onClick={() => jumpToEvidence(uid)}
                            >
                              #{uid}
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                    <p className="seg-row__text">{sig.detail}</p>
                  </div>
                ))
              )}
            </div>
          </div>

          {ineffRes.signals.length > 0 && (
            <div className="card">
              <strong>발언 번호 참조표</strong>
              <div className="seg-list">
                {parsedUtterances.map((u) => (
                  <div
                    key={u.id}
                    ref={(el) => {
                      if (el) uttRefs.current.set(u.id, el);
                      else uttRefs.current.delete(u.id);
                    }}
                    className={`seg-row${highlightedId === u.id ? ' seg-row--highlight' : ''}`}
                  >
                    <div className="seg-row__head">
                      <strong>{u.speaker}</strong>
                      <span className="mono muted">#{u.id}</span>
                    </div>
                    <p className="seg-row__text">{u.text}</p>
                  </div>
                ))}
              </div>
            </div>
          )}
        </>
      )}
    </>
  );
}
