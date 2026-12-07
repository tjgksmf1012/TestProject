import { useState } from 'react';
import { showcaseApi } from '../api.ts';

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

function parseScriptText(raw: string): ScriptUtterance[] {
  return raw
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line, idx) => {
      const colon = line.indexOf(':');
      const speaker = colon > 0 ? line.slice(0, colon).trim() : `화자 ${(idx % 2) + 1}`;
      const text = colon > 0 ? line.slice(colon + 1).trim() : line;
      return { id: idx + 1, speaker, text, start_sec: idx * 5, end_sec: idx * 5 + 4.5 };
    });
}

export function MeetingLabs({
  mode,
  initialUtterances,
  inefficientPreset,
  onRunComplete,
}: {
  mode: 'meeting' | 'utterance' | 'inefficiency';
  initialUtterances: ScriptUtterance[];
  inefficientPreset: ScriptUtterance[];
  onRunComplete: () => void;
}) {
  const [script, setScript] = useState(() =>
    toScriptText(mode === 'inefficiency' ? inefficientPreset : initialUtterances),
  );
  const [aiMode, setAiMode] = useState<'hybrid' | 'rule'>('hybrid');
  const [useSemantic, setUseSemantic] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [meetingRes, setMeetingRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.analyzeMeeting>> | null
  >(null);
  const [uttRes, setUttRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.classifyUtterances>> | null
  >(null);
  const [ineffRes, setIneffRes] = useState<
    Awaited<ReturnType<typeof showcaseApi.analyzeInefficiency>> | null
  >(null);

  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      const utterances =
        mode === 'inefficiency' && script === toScriptText(inefficientPreset)
          ? inefficientPreset
          : parseScriptText(script);
      if (mode === 'meeting') {
        setMeetingRes(await showcaseApi.analyzeMeeting({ utterances, mode: aiMode }));
      } else if (mode === 'utterance') {
        setUttRes(await showcaseApi.classifyUtterances({ utterances, mode: aiMode }));
      } else {
        setIneffRes(await showcaseApi.analyzeInefficiency({ utterances, use_semantic: useSemantic }));
      }
      onRunComplete();
    } catch (e) {
      setError(e instanceof Error ? e.message : '분석 실패');
    } finally {
      setBusy(false);
    }
  };

  const title =
    mode === 'meeting'
      ? '회의 종합 분석 · 업무 추출 · 하이라이트'
      : mode === 'utterance'
        ? '한국어 13종 발화유형 분류'
        : '회의 비효율 5대 시그널 탐지';

  const sub =
    mode === 'meeting'
      ? '요약 · 결정사항 · 근거 발화가 연결된 업무 후보 추출'
      : mode === 'utterance'
        ? '제안·결정·동의·업무할당·리스크 등 13종 한국어 발화 의도 분류'
        : '반복 발언 · 주제 이탈 · 발화 겹침 · 발언 편중 · 미응답 질문 관찰';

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
            onClick={() => setScript(toScriptText(initialUtterances))}
          >
            스프린트 회의 샘플
          </button>
          <button
            type="button"
            className="btn btn--sm"
            onClick={() => setScript(toScriptText(inefficientPreset))}
          >
            비효율 패턴 샘플
          </button>
        </div>
      </div>

      <div className="card">
        <textarea className="textarea" value={script} onChange={(e) => setScript(e.target.value)} />
        <div className="row">
          {mode !== 'inefficiency' ? (
            <select
              className="select"
              value={aiMode}
              onChange={(e) => setAiMode(e.target.value as 'hybrid' | 'rule')}
            >
              <option value="hybrid">로컬 LLM + 구조화 (권장)</option>
              <option value="rule">규칙 기준선만 (초고속)</option>
            </select>
          ) : (
            <label className="row" style={{ gap: 6, fontSize: 13 }}>
              <input
                type="checkbox"
                checked={useSemantic}
                onChange={(e) => setUseSemantic(e.target.checked)}
              />
              bge-m3 시맨틱 임베딩 탐지 활성화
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
        {error && <div className="err-box">{error}</div>}
      </div>

      {mode === 'meeting' && meetingRes && (
        <div className="grid-2">
          <div className="card">
            <div className="row" style={{ justifyContent: 'space-between' }}>
              <strong>요약 & 결정사항</strong>
              <span className="badge badge--ok mono">{meetingRes.latency_ms}ms</span>
            </div>
            <p style={{ margin: 0, fontSize: 14, lineHeight: 1.6 }}>{meetingRes.summary}</p>
            <div className="seg-list">
              {meetingRes.decisions.map((d, i) => (
                <div key={i} className="seg-row">
                  <span className="badge badge--accent">결정</span>
                  <p className="seg-row__text">{d}</p>
                </div>
              ))}
            </div>
          </div>

          <div className="card">
            <strong>추출된 업무 후보 ({meetingRes.tasks.length}건)</strong>
            <div className="seg-list">
              {meetingRes.tasks.map((t, i) => (
                <div key={i} className="seg-row">
                  <div className="seg-row__head">
                    <strong>{t.title}</strong>
                    <span className="badge mono">근거 #{t.evidence_ids.join(', #') || '-'}</span>
                  </div>
                  <div className="row" style={{ fontSize: 12 }}>
                    {t.assignee_hint && <span className="badge">담당: {t.assignee_hint}</span>}
                    {t.due_date_hint && <span className="badge badge--warn">기한: {t.due_date_hint}</span>}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {mode === 'utterance' && uttRes && (
        <div className="card">
          <div className="row">
            <span className="badge badge--accent">{uttRes.engine}</span>
            <span className="badge badge--ok mono">{uttRes.latency_ms}ms</span>
          </div>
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

      {mode === 'inefficiency' && ineffRes && (
        <div className="card">
          <div className="row">
            <span className="badge badge--accent">{ineffRes.engine}</span>
            <span className="badge badge--ok mono">{ineffRes.latency_ms}ms</span>
            <span className="badge badge--warn">관찰 {ineffRes.signal_count}건</span>
          </div>
          <div className="seg-list">
            {ineffRes.signals.length === 0 ? (
              <span className="muted">탐지된 비효율 패턴이 없습니다.</span>
            ) : (
              ineffRes.signals.map((sig, i) => (
                <div key={i} className="seg-row">
                  <div className="seg-row__head">
                    <span className="badge badge--warn">{sig.kind_ko}</span>
                    <span className="mono muted">{sig.method}</span>
                  </div>
                  <p className="seg-row__text">{sig.detail}</p>
                </div>
              ))
            )}
          </div>
        </div>
      )}
    </>
  );
}
