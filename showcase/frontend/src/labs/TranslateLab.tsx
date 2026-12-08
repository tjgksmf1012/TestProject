import { useEffect, useRef, useState } from 'react';
import { isAbortError, showcaseApi } from '../api.ts';
import { InferenceLoadingCard } from '../components/InferenceLoadingCard.tsx';
import { fmtLatency, labelEngine, LANGUAGE_OPTIONS } from '../labels.ts';

interface SampleItem {
  source_lang: string;
  target_lang: string;
  text: string;
  glossary: Record<string, string>;
}

const COMPARE_CHOICES = [
  { id: 'qwen', label: 'Qwen2.5-3B' },
  { id: 'translategemma', label: 'TranslateGemma-4B' },
  { id: 'nllb', label: 'NLLB-200' },
] as const;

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
  const [compareEngines, setCompareEngines] = useState<string[]>(['qwen', 'nllb']);
  const [glossaryText, setGlossaryText] = useState('팀플로우=TeamFlow, 칸반=Kanban');
  const [singleBusy, setSingleBusy] = useState(false);
  const [compareBusy, setCompareBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [single, setSingle] = useState<Awaited<ReturnType<typeof showcaseApi.translate>> | null>(
    null,
  );
  const [compared, setCompared] = useState<
    Awaited<ReturnType<typeof showcaseApi.translateCompare>>['results'] | null
  >(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => () => abortRef.current?.abort(), []);

  const parseGlossary = (): Record<string, string> => {
    const out: Record<string, string> = {};
    for (const part of glossaryText.split(',')) {
      // SCFE-007: 값에 '=' 가 포함된 경우도 안전하게 첫 '=' 기준으로 분리
      const eq = part.indexOf('=');
      if (eq <= 0) continue;
      const k = part.slice(0, eq).trim();
      const v = part.slice(eq + 1).trim();
      if (k && v) out[k] = v;
    }
    return out;
  };

  const sameLang = sourceLang === targetLang;
  const busy = singleBusy || compareBusy;

  const swapLanguages = () => {
    const prevSrc = sourceLang;
    setSourceLang(targetLang);
    setTargetLang(prevSrc);
  };

  const toggleCompareEngine = (id: string) => {
    setCompareEngines((prev) =>
      prev.includes(id)
        ? prev.length > 2
          ? prev.filter((x) => x !== id)
          : prev
        : [...prev, id],
    );
  };

  const copyOut = async (key: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1500);
    } catch {
      setError('클립보드 복사에 실패했습니다.');
    }
  };

  const runSingle = async () => {
    if (busy || !text.trim() || sameLang) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setSingleBusy(true);
    setError(null);
    setCompared(null);
    try {
      const res = await showcaseApi.translate(
        {
          text,
          source_lang: sourceLang,
          target_lang: targetLang,
          engine,
          glossary: parseGlossary(),
        },
        ctrl.signal,
      );
      setSingle(res);
      onRunComplete();
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : '번역에 실패했습니다.');
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
      setSingleBusy(false);
    }
  };

  const runCompare = async () => {
    if (busy || !text.trim() || sameLang || compareEngines.length < 2) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setCompareBusy(true);
    setError(null);
    setSingle(null);
    try {
      const res = await showcaseApi.translateCompare(
        {
          text,
          source_lang: sourceLang,
          target_lang: targetLang,
          engines: compareEngines,
          glossary: parseGlossary(),
        },
        ctrl.signal,
      );
      setCompared(res.results);
      onRunComplete();
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : '엔진 비교에 실패했습니다.');
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null;
      setCompareBusy(false);
    }
  };

  return (
    <>
      <div className="stage__head">
        <div>
          <h1 className="stage__title">AI 번역 · 용어집 · 엔진 비교</h1>
          <p className="stage__sub">전문 용어를 유지한 로컬 GPU 다국어 번역과 모델별 속도·품질 비교</p>
        </div>
        <div className="row">
          {samples.map((s, idx) => (
            <button
              key={idx}
              type="button"
              className="btn btn--sm"
              disabled={busy}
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
          <label className="field-inline" htmlFor="tr-src-lang">
            <span className="field-inline__label">원문 언어</span>
            <select
              id="tr-src-lang"
              className="select"
              value={sourceLang}
              onChange={(e) => setSourceLang(e.target.value)}
            >
              {LANGUAGE_OPTIONS.map((l) => (
                <option key={l.code} value={l.code}>
                  {l.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="btn btn--sm"
            onClick={swapLanguages}
            aria-label="원문 언어와 번역 언어 맞바꾸기"
            title="언어 맞바꾸기"
          >
            ⇄
          </button>
          <label className="field-inline" htmlFor="tr-tgt-lang">
            <span className="field-inline__label">번역 언어</span>
            <select
              id="tr-tgt-lang"
              className="select"
              value={targetLang}
              onChange={(e) => setTargetLang(e.target.value)}
            >
              {LANGUAGE_OPTIONS.map((l) => (
                <option key={l.code} value={l.code}>
                  {l.label}
                </option>
              ))}
            </select>
          </label>
          <label className="field-inline" htmlFor="tr-engine">
            <span className="field-inline__label">단일 번역 엔진</span>
            <select
              id="tr-engine"
              className="select"
              value={engine}
              onChange={(e) => setEngine(e.target.value)}
            >
              <option value="qwen">Qwen2.5-3B (권장)</option>
              <option value="translategemma">TranslateGemma-4B</option>
              <option value="nllb">NLLB-200 (초고속)</option>
            </select>
          </label>
          <label className="field-inline" style={{ flex: '1 1 200px' }} htmlFor="tr-glossary">
            <span className="field-inline__label">용어집</span>
            <input
              id="tr-glossary"
              type="text"
              className="input"
              style={{ width: '100%' }}
              placeholder="예: 팀플로우=TeamFlow, 칸반=Kanban"
              value={glossaryText}
              onChange={(e) => setGlossaryText(e.target.value)}
            />
          </label>
        </div>

        <label className="field-stack" htmlFor="tr-input">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <span className="field-inline__label">번역할 문장</span>
            <span className="mono muted" style={{ fontSize: 11 }}>
              {text.length.toLocaleString('ko-KR')} / 8,000자
            </span>
          </div>
          <textarea
            id="tr-input"
            className="textarea"
            maxLength={8000}
            value={text}
            onChange={(e) => setText(e.target.value)}
          />
        </label>

        {sameLang && (
          <p className="muted" style={{ margin: 0, fontSize: 12 }}>
            원문 언어와 번역 언어가 같습니다. 다른 언어를 선택하거나 맞바꾸기(⇄)를 눌러 주세요.
          </p>
        )}

        <div className="row" style={{ justifyContent: 'space-between' }}>
          <div className="row">
            <button
              type="button"
              className="btn btn--primary"
              disabled={busy || !text.trim() || sameLang}
              onClick={() => void runSingle()}
            >
              {singleBusy ? '번역 중…' : '번역 실행'}
            </button>
            <button
              type="button"
              className="btn"
              disabled={busy || !text.trim() || sameLang || compareEngines.length < 2}
              onClick={() => void runCompare()}
            >
              {compareBusy ? '비교 중…' : `선택 엔진 비교 (${compareEngines.length}개)`}
            </button>
          </div>
          <div className="row" role="group" aria-label="비교 대상 번역 엔진 선택">
            {COMPARE_CHOICES.map((c) => (
              <label key={c.id} className="row" style={{ gap: 4, fontSize: 12 }}>
                <input
                  type="checkbox"
                  checked={compareEngines.includes(c.id)}
                  onChange={() => toggleCompareEngine(c.id)}
                />
                {c.label}
              </label>
            ))}
          </div>
        </div>

        <div role="alert" aria-live="assertive" className="alert-slot">
          {error && <div className="err-box">{error}</div>}
        </div>
      </div>

      {busy && (
        <InferenceLoadingCard
          label={compareBusy ? '선택한 번역 엔진 비교 실행 중…' : 'AI 번역 생성 중…'}
          onCancel={() => abortRef.current?.abort()}
        />
      )}

      {single && !busy && (
        <div className="card">
          <div className="row" style={{ justifyContent: 'space-between' }}>
            <div className="row">
              <span className="badge badge--accent">{labelEngine(single.effective_engine)}</span>
              <span className="badge badge--ok mono">{fmtLatency(single.latency_ms)}</span>
              {single.cached && <span className="badge">캐시 적중</span>}
              {single.fallback_note && <span className="badge badge--warn">{single.fallback_note}</span>}
            </div>
            <button
              type="button"
              className="btn btn--sm"
              onClick={() => void copyOut('single', single.translated_text)}
            >
              {copiedKey === 'single' ? '복사됨 ✓' : '번역 복사'}
            </button>
          </div>
          <p className="translated-out">{single.translated_text}</p>
          {single.effective_engine.toLowerCase().includes('nllb') &&
            Object.keys(parseGlossary()).length > 0 && (
              <span className="muted" style={{ fontSize: 11 }}>
                NLLB-200은 범용 신경망 번역 엔진으로 사용자 용어집은 적용되지 않습니다.
              </span>
            )}
        </div>
      )}

      {compared && !busy && (
        <div className="grid-2">
          {compared.map((item, idx) => (
            <div key={`${item.requested_engine}-${idx}`} className="card">
              <div className="row" style={{ justifyContent: 'space-between' }}>
                <div className="row">
                  <span className="badge badge--accent">{labelEngine(item.effective_engine)}</span>
                  <span className="badge badge--ok mono">{fmtLatency(item.latency_ms)}</span>
                </div>
                <button
                  type="button"
                  className="btn btn--sm"
                  onClick={() => void copyOut(`cmp-${idx}`, item.translated_text)}
                >
                  {copiedKey === `cmp-${idx}` ? '복사됨 ✓' : '복사'}
                </button>
              </div>
              <p className="translated-out translated-out--sm">{item.translated_text}</p>
              {item.effective_engine.toLowerCase().includes('nllb') &&
                Object.keys(parseGlossary()).length > 0 && (
                  <span className="muted" style={{ fontSize: 11 }}>
                    범용 신경망 번역 · 사용자 용어집 미적용 (LLM 번역과 용어 일관성 비교용)
                  </span>
                )}
              {item.fallback_note && (
                <span className="muted" style={{ fontSize: 11 }}>
                  {item.fallback_note}
                </span>
              )}
            </div>
          ))}
        </div>
      )}
    </>
  );
}
