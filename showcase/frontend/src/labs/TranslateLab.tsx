import { useState } from 'react';
import { showcaseApi } from '../api.ts';

interface SampleItem {
  source_lang: string;
  target_lang: string;
  text: string;
  glossary: Record<string, string>;
}

export function TranslateLab({
  samples,
  onRunComplete,
}: {
  samples: SampleItem[];
  onRunComplete: () => void;
}) {
  const first = samples[0];
  const [text, setText] = useState(
    first?.text ?? '이번 주 금요일까지 팀플로우 실시간 자막 파이프라인을 완성하겠습니다.',
  );
  const [sourceLang, setSourceLang] = useState(first?.source_lang ?? 'ko');
  const [targetLang, setTargetLang] = useState(first?.target_lang ?? 'en');
  const [engine, setEngine] = useState('qwen');
  const [glossaryText, setGlossaryText] = useState('팀플로우=TeamFlow, 칸반=Kanban');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [single, setSingle] = useState<Awaited<ReturnType<typeof showcaseApi.translate>> | null>(
    null,
  );
  const [compared, setCompared] = useState<
    Awaited<ReturnType<typeof showcaseApi.translateCompare>>['results'] | null
  >(null);

  const parseGlossary = (): Record<string, string> => {
    const out: Record<string, string> = {};
    for (const part of glossaryText.split(',')) {
      const [k, v] = part.split('=').map((s) => s.trim());
      if (k && v) out[k] = v;
    }
    return out;
  };

  const runSingle = async () => {
    setBusy(true);
    setError(null);
    setCompared(null);
    try {
      const res = await showcaseApi.translate({
        text,
        source_lang: sourceLang,
        target_lang: targetLang,
        engine,
        glossary: parseGlossary(),
      });
      setSingle(res);
      onRunComplete();
    } catch (e) {
      setError(e instanceof Error ? e.message : '번역 실패');
    } finally {
      setBusy(false);
    }
  };

  const runCompare = async () => {
    setBusy(true);
    setError(null);
    setSingle(null);
    try {
      const res = await showcaseApi.translateCompare({
        text,
        source_lang: sourceLang,
        target_lang: targetLang,
        engines: ['qwen', 'nllb'],
        glossary: parseGlossary(),
      });
      setCompared(res.results);
      onRunComplete();
    } catch (e) {
      setError(e instanceof Error ? e.message : '비교 실패');
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">AI 번역 · 용어집 · 엔진 비교</h1>
          <p className="stage__sub">전문 용어를 유지한 로컬 GPU 다국어 번역 및 모델 속도 비교</p>
        </div>
        <div className="row">
          {samples.map((s, idx) => (
            <button
              key={idx}
              type="button"
              className="btn btn--sm"
              onClick={() => {
                setText(s.text);
                setSourceLang(s.source_lang);
                setTargetLang(s.target_lang);
                setGlossaryText(
                  Object.entries(s.glossary)
                    .map(([k, v]) => `${k}=${v}`)
                    .join(', '),
                );
              }}
            >
              샘플 {idx + 1} ({s.source_lang.toUpperCase()}→{s.target_lang.toUpperCase()})
            </button>
          ))}
        </div>
      </div>

      <div className="card">
        <div className="row">
          <select className="select" value={sourceLang} onChange={(e) => setSourceLang(e.target.value)}>
            <option value="ko">한국어</option>
            <option value="en">English</option>
            <option value="ja">日本語</option>
            <option value="zh">中文</option>
          </select>
          <span className="muted">→</span>
          <select className="select" value={targetLang} onChange={(e) => setTargetLang(e.target.value)}>
            <option value="en">English</option>
            <option value="ko">한국어</option>
            <option value="ja">日本語</option>
            <option value="zh">中文</option>
            <option value="es">Español</option>
            <option value="de">Deutsch</option>
          </select>
          <select className="select" value={engine} onChange={(e) => setEngine(e.target.value)}>
            <option value="qwen">Qwen2.5-3B-Instruct (로컬 캐시)</option>
            <option value="translategemma">TranslateGemma-4B</option>
            <option value="nllb">NLLB-200 (초저지연)</option>
          </select>
          <input
            type="text"
            className="input"
            style={{ flex: '1 1 200px' }}
            placeholder="용어집: 원어=번역어, ..."
            value={glossaryText}
            onChange={(e) => setGlossaryText(e.target.value)}
          />
        </div>

        <textarea className="textarea" value={text} onChange={(e) => setText(e.target.value)} />

        <div className="row">
          <button
            type="button"
            className="btn btn--primary"
            disabled={busy || !text.trim()}
            onClick={() => void runSingle()}
          >
            {busy ? '번역 중…' : '번역 실행'}
          </button>
          <button
            type="button"
            className="btn"
            disabled={busy || !text.trim()}
            onClick={() => void runCompare()}
          >
            Qwen vs NLLB 나란히 비교
          </button>
        </div>

        {error && <div className="err-box">{error}</div>}
      </div>

      {single && (
        <div className="card">
          <div className="row">
            <span className="badge badge--accent">{single.effective_engine}</span>
            <span className="badge badge--ok mono">{single.latency_ms}ms</span>
            {single.cached && <span className="badge">캐시 적중</span>}
            {single.fallback_note && <span className="badge badge--warn">{single.fallback_note}</span>}
          </div>
          <p style={{ margin: 0, fontSize: 18, lineHeight: 1.6, color: 'var(--sky)' }}>
            {single.translated_text}
          </p>
        </div>
      )}

      {compared && (
        <div className="grid-2">
          {compared.map((item, idx) => (
            <div key={idx} className="card">
              <div className="row" style={{ justifyContent: 'space-between' }}>
                <span className="badge badge--accent">{item.effective_engine}</span>
                <span className="badge badge--ok mono">{item.latency_ms}ms</span>
              </div>
              <p style={{ margin: 0, fontSize: 16, lineHeight: 1.6, color: 'var(--sky)' }}>
                {item.translated_text}
              </p>
              {item.fallback_note && <span className="muted" style={{ fontSize: 11 }}>{item.fallback_note}</span>}
            </div>
          ))}
        </div>
      )}
    </>
  );
}
